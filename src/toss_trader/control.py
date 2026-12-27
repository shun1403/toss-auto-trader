"""CLI: `uv run toss-trader <명령>` (계획서 10.1, Task 14).

`status`, `stop`은 트레이더가 꺼져 있어도 DB와 공유 토큰 캐시로 동작한다.
계좌번호·토큰은 출력하지 않는다.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from toss_trader.config import Config, MissingSecretsError, Mode, load_config, load_secrets

KST = ZoneInfo("Asia/Seoul")
CLI_MODES = ("observe", "paper", "approve")


def effective_mode(config: Config, ledger) -> Mode:
    """CLI로 바꾼 모드(observe/paper/approve)가 있으면 그것, 없으면 설정 파일 값. auto는 설정 파일로만."""
    override = ledger.get_state("mode")
    if override in CLI_MODES:
        return Mode(override)
    return config.app.mode


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="toss-trader")
    p.add_argument("--config-dir", default="config")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="모드·중지 상태·전략 현금·보유·미체결·오늘 손익·근거 카드 요약")
    sub.add_parser("stop", help="긴급정지: 킬 스위치 + 미체결 주문 전부 취소")
    r = sub.add_parser("resume", help="킬 스위치·중지 해제")
    r.add_argument("--confirm", action="store_true")
    m = sub.add_parser("mode", help="모드 전환 (auto는 설정 파일 + 재시작으로만)")
    m.add_argument("mode")
    sub.add_parser("pending", help="승인 대기 주문")
    e = sub.add_parser("evidence", help="근거 카드 보기")
    e.add_argument("date", nargs="?", default=None, help="YYYY-MM-DD (기본 오늘)")
    a = sub.add_parser("approve", help="승인 (트레이더가 위험 게이트 재검증 후 제출)")
    a.add_argument("id")
    rj = sub.add_parser("reject", help="거절")
    rj.add_argument("id")
    c = sub.add_parser("classify", help="격리된 입금 분류")
    c.add_argument("id", type=int)
    c.add_argument("kind", choices=["dividend", "ignore"])
    ck = sub.add_parser("check", help="API 연결과 화이트리스트 후보 점검")
    ck.add_argument("--symbols", default=None)
    db = sub.add_parser("dashboard", help="브라우저 대시보드 (http://127.0.0.1:8765)")
    db.add_argument("--port", type=int, default=8765)
    db.add_argument("--no-browser", action="store_true")
    db.add_argument("--ensure", action="store_true",
                    help="대시보드 열기: 떠 있으면 브라우저만 열고, 꺼져 있으면 창 없이 띄운 뒤 연다(바로가기용)")
    pc = sub.add_parser("path-check", help="실거래 16-1: 체결되지 않을 가격 1주 매수 → 접수 확인 → 즉시 취소")
    pc.add_argument("--yes", action="store_true", help="확인 질문 생략")
    return p


def _open(config: Config):
    from toss_trader.ledger import Ledger

    ledger = Ledger.open(config.app.paths.db_path)
    ledger.ensure_initial(config.risk.initial_capital_krw)
    return ledger


def _secrets(config: Config):
    return load_secrets(env_file=os.environ.get("TOSS_TRADER_SECRETS_FILE") or config.app.paths.secrets_file)


# ---------------------------------------------------------------- 명령


def status_lines(config: Config, ledger) -> list[str]:
    from toss_trader.execution import OPEN_STATES, IntentState
    from toss_trader.kill_switch import KillSwitch

    today = datetime.now(KST).date()
    ks = KillSwitch(ledger, config.app.paths.kill_file)
    mode = effective_mode(config, ledger)
    out = [
        f"모드: {mode.value}  (설정 파일: {config.app.mode.value}, live_trading={config.app.live_trading}, "
        f"LIVE_ARMED={config.app.paths.live_armed_file.exists()})",
        f"킬 스위치: {'활성' if ks.kill_active() else '해제'}  중지 상태: {ks.halt_state(today).value} "
        f"{ledger.get_state('halt_reason') or ''}".rstrip(),
        f"전략 현금: {ledger.strategy_cash():,}원  (운용 원금 {ledger.capital_base():,}원 = 최초 배정금 "
        f"{ledger.initial_capital():,}원 + 편입·제외 {ledger.capital_base() - ledger.initial_capital():+,}원, "
        f"운용하지 않는 돈 {ledger.excluded_external_cash_krw():,}원)",
    ]
    positions = ledger.positions()
    for p in positions:
        out.append(f"보유: {p.symbol} {p.qty}주 · 매입원가 {p.cost_basis_krw:,}원 · 누적 실현손익 {p.realized_pnl_krw:,}원")
    if not positions:
        out.append("보유: 없음")
    rows = ledger.conn.execute(
        f"SELECT intent_id, side, symbol, qty, limit_price, state FROM order_intents WHERE state IN "
        f"({','.join('?' * (len(OPEN_STATES) + 2))}) ORDER BY created_at",
        [s.value for s in OPEN_STATES] + [IntentState.AWAITING_USER.value, IntentState.USER_APPROVED.value],
    ).fetchall()
    out.append("미체결/대기: " + ("없음" if not rows else ""))
    for iid, side, sym, qty, price, state in rows:
        out.append(f"  {iid[:8]} {side} {sym} {qty}주 @ {price:,} [{state}]")
    out.append(f"오늘 확정손익: {ledger.realized_pnl_net_on(today):,}원")
    q = ledger.unclassified_quarantine()
    if q:
        out.append("격리된 입금(분류 필요): " + ", ".join(f"#{i} {a:,}원" for i, a in q))
    row = ledger.conn.execute(
        "SELECT decided_at, decision, reason_codes FROM evidence_dossiers WHERE substr(decided_at,1,10)=? "
        "ORDER BY id DESC LIMIT 1", (today.isoformat(),)).fetchone()
    out.append(f"오늘 근거 카드: {row[1]} ({row[0][11:16]}) 사유 {json.loads(row[2]) or '-'}" if row
               else "오늘 근거 카드: 없음")
    out.append(f"트레이더 하트비트: {ledger.get_state('heartbeat') or '없음'}")
    return out


def cmd_status(config: Config) -> int:
    print("\n".join(status_lines(config, _open(config))))
    return 0


async def _cancel_all_live(config: Config) -> list[str]:
    from toss_trader.live_broker import LiveOrderAdapter
    from toss_trader.runtime import open_runtime

    out = []
    secrets = _secrets(config)
    async with open_runtime(config, secrets) as rt:
        if rt.client.account_seq is None:
            from toss_trader.checks import select_account

            rt.client.account_seq = select_account(await rt.client.get_accounts()).account_seq
        adapter = LiveOrderAdapter(rt.client, live_trading=False, armed_file=config.app.paths.live_armed_file,
                                   mode=lambda: Mode.OBSERVE)
        for o in await adapter.list_orders("OPEN"):
            try:
                ack = await adapter.cancel_order(o.order_id)
                out.append(f"취소 요청: {o.order_id} {o.side} {o.symbol} {o.quantity}주 → {ack.order_id}")
            except Exception as e:
                out.append(f"취소 실패: {o.order_id} ({type(e).__name__}: {e}) — 토스 앱에서 직접 확인하세요")
    return out


def cmd_stop(config: Config) -> int:
    from toss_trader.kill_switch import KillSwitch

    ledger = _open(config)
    KillSwitch(ledger, config.app.paths.kill_file).activate("CLI stop")
    ledger.set_state("cancel_all_requested", datetime.now(KST).isoformat())
    print("킬 스위치 활성: 신규 주문 100% 차단 (HALT_ALL)")
    try:
        results = asyncio.run(_cancel_all_live(config))
        print("\n".join(results) if results else "실계좌 미체결 주문: 없음")
    except MissingSecretsError as e:
        print(f"주의: 비밀값이 없어 실계좌 미체결을 조회하지 못함 ({e.missing}). 토스 앱에서 확인하세요.")
        return 1
    except Exception as e:
        print(f"주의: 실계좌 미체결 취소 실패 ({type(e).__name__}: {e}). 토스 앱에서 직접 취소하세요.")
        return 1
    print("트레이더가 실행 중이면 페이퍼 주문도 취소된다(cancel_all_requested). 재개: toss-trader resume --confirm")
    return 0


def cmd_resume(config: Config, confirm: bool) -> int:
    from toss_trader.kill_switch import KillSwitch

    if not confirm:
        print("resume에는 --confirm이 필요합니다. 중지 원인을 해결했는지 먼저 확인하세요.", file=sys.stderr)
        return 2
    ledger = _open(config)
    KillSwitch(ledger, config.app.paths.kill_file).resume(confirm=True)
    print("중지 해제됨. 다음 판단부터 정상 동작합니다.")
    return 0


def cmd_mode(config: Config, mode: str) -> int:
    if mode == "auto":
        print("auto 모드는 config/app.toml의 mode 수정 + 재시작으로만 바꿀 수 있습니다.", file=sys.stderr)
        return 2
    if mode not in CLI_MODES:
        print(f"알 수 없는 모드: {mode} (observe|paper|approve)", file=sys.stderr)
        return 2
    from toss_trader.config import paper_only_block_reason

    blocked = paper_only_block_reason(config.strategy, Mode(mode))
    if blocked:
        print(f"모드를 바꾸지 않았습니다: {blocked}. 먼저 set_profile.py로 다른 성향을 고르세요.", file=sys.stderr)
        return 2
    ledger = _open(config)
    ledger.set_state("mode", mode)
    ledger.log_event("INFO", "MODE_CHANGED", mode)
    print(f"모드: {mode}")
    return 0


def _queue(config: Config):
    from toss_trader.approval import ApprovalQueue
    from toss_trader.execution import Executor

    ledger = _open(config)
    ex = Executor(ledger, port=None, now=lambda: datetime.now(KST))  # type: ignore[arg-type]

    async def no_reeval(row):  # CLI는 기록만 한다. 재검증·제출은 트레이더가 한다.
        raise RuntimeError("CLI에서는 재검증하지 않음")

    return ApprovalQueue(ex, no_reeval, schedule=config.strategy.schedule, now=lambda: datetime.now(KST))


def cmd_pending(config: Config) -> int:
    rows = _queue(config).pending()
    if not rows:
        print("승인 대기 주문 없음")
    for r in rows:
        print(f"{r['intent_id'][:8]} {r['side']} {r['symbol']} {r['qty']}주 @ {r['limit_price']:,} (생성 {r['created_at'][11:16]})")
    return 0


def cmd_approve(config: Config, ident: str, approve: bool) -> int:
    from toss_trader.approval import ApprovalError

    q = _queue(config)
    try:
        iid = q.grant(ident, by="cli") if approve else q.reject(ident, by="cli")
    except ApprovalError as e:
        print(f"오류: {e}", file=sys.stderr)
        return 1
    print(f"{'승인' if approve else '거절'}: {iid[:8]}" + (" — 트레이더가 위험 게이트를 다시 확인한 뒤 제출합니다" if approve else ""))
    return 0


def cmd_classify(config: Config, event_id: int, kind: str) -> int:
    from toss_trader.ledger import LedgerError

    ledger = _open(config)
    try:
        ledger.classify(event_id, kind)  # type: ignore[arg-type]
    except LedgerError as e:
        print(f"오류: {e}", file=sys.stderr)
        return 1
    print(f"#{event_id} → {kind}. 전략 현금: {ledger.strategy_cash():,}원")
    return 0


def cmd_evidence(config: Config, day: str | None) -> int:
    d = date.fromisoformat(day) if day else datetime.now(KST).date()
    path = config.app.paths.reports_dir / "evidence" / f"{d.strftime('%Y%m%d')}.md"
    if path.exists():
        print(path.read_text(encoding="utf-8"))
        return 0
    print(f"{d} 근거 카드 없음")
    return 1


async def _cmd_check(config: Config, symbols_arg: str | None) -> int:
    from toss_trader.checks import DEFAULT_CANDIDATES, render_check, run_check
    from toss_trader.runtime import open_runtime

    secrets = _secrets(config)
    if symbols_arg:
        symbols = [s.strip() for s in symbols_arg.split(",") if s.strip()]
    else:
        symbols = list(dict.fromkeys([*config.risk.whitelist, *DEFAULT_CANDIDATES]))
    async with open_runtime(config, secrets) as rt:
        report = await run_check(rt.client, symbols, config.risk, today=datetime.now(KST).date(),
                                 preferred_account_seq=rt.client.account_seq)
    print(render_check(report))
    return 0 if report.ok else 1


async def path_check(config: Config, *, now=None, confirm=None, config_dir: Path = Path("config")) -> int:
    """Task 16-1 경로 점검. approve 모드 + LIVE_TRADING + LIVE_ARMED에서만 동작한다."""
    from toss_trader.checks import select_account
    from toss_trader.execution import IntentState
    from toss_trader.live_broker import LiveOrderAdapter, transmission_allowed
    from toss_trader.main import TossGateway, TraderApp
    from toss_trader.market_data import MarketDataCache
    from toss_trader.money import round_to_tick
    from toss_trader.reconciliation import ClientAccount
    from toss_trader.risk import OrderRequest, evaluate
    from toss_trader.runtime import open_runtime

    now = now or (lambda: datetime.now(KST))
    confirm = confirm or (lambda text: input(f"{text} 진행할까요? [y/N] ").strip().lower() == "y")
    ledger = _open(config)
    mode = effective_mode(config, ledger)
    paths = config.app.paths
    if mode is not Mode.APPROVE or not transmission_allowed(config.app.live_trading, paths.live_armed_file, mode):
        print("경로 점검은 approve 모드 + live_trading=true + state/LIVE_ARMED에서만 실행합니다.", file=sys.stderr)
        return 2
    async with open_runtime(config, _secrets(config)) as rt:
        c = rt.client
        if c.account_seq is None:
            c.account_seq = select_account(await c.get_accounts()).account_seq
        gw = TossGateway(c, MarketDataCache(fetch_prices=c.get_prices, max_age_sec=config.risk.price_max_age_sec,
                                            now=now))
        port = LiveOrderAdapter(c, live_trading=config.app.live_trading, armed_file=paths.live_armed_file,
                                mode=lambda: mode)
        app = TraderApp(config, ledger, gw, port, ClientAccount(c), mode=lambda: mode, port_kind="live", now=now,
                        config_dir=config_dir)
        await app._refresh_commission()
        symbol = app.symbol
        quote = await gw.quote(symbol)
        limits = await gw.price_limits(symbol)
        if quote.price is None or limits is None:
            print("현재가 또는 상·하한가를 확인할 수 없습니다.", file=sys.stderr)
            return 1
        price = round_to_tick(limits[0], is_etf=True, direction="up")
        if not confirm(f"[경로 점검] {symbol} 1주 매수 지정가 {price:,}원 (현재가 {quote.price:,}, 하한가 {limits[0]:,})"):
            print("취소했습니다.")
            return 1
        iid = app.executor.create_intent(symbol=symbol, side="BUY", qty=1, limit_price=price, dossier_id=None,
                                         reason="PATH_CHECK")
        result = evaluate(OrderRequest(symbol, "BUY", 1, price, "LIMIT", iid, path_check=True),
                          await app.risk_context(symbol, None), config.risk)
        if not result.approved or result.order is None:
            app.executor.set_state(iid, IntentState.REJECTED, risk_result_json=result.to_json())
            print(f"위험 게이트 거부: {[r.value for r in result.rejects]}", file=sys.stderr)
            return 1
        app.executor.set_state(iid, IntentState.USER_APPROVED, approved_by="cli-path-check",
                               approved_at=now().isoformat())
        state = await app.executor.submit(result.order)
        print(f"제출 결과: {state.value}")
        if state is not IntentState.ACCEPTED:
            return 1
        await app.executor.cancel_intent(iid)
        final = app.executor.intent(iid)["state"]
        print(f"취소 후 상태: {final}")
        r = await app.reconcile("path-check")
        print(f"대사: {'OK' if r else '불일치 — status와 토스 앱 확인'}")
        ok = final == IntentState.CANCELED and r
        ledger.log_event("INFO" if ok else "ERROR", "PATH_CHECK_OK" if ok else "PATH_CHECK_FAILED", iid[:8])
        print("트레이더 서비스가 켜져 있다면 logs\\trader.log에서 personal:order 이벤트 수신도 확인하세요.")
        return 0 if ok else 1


def _say(message: str, *, error: bool = False) -> None:
    """콘솔이 있으면 출력하고, 창 없는 실행(pythonw 바로가기)에서 오류면 Windows 메시지 상자로 알린다."""
    if sys.stdout is not None and not error:
        print(message)
        return
    if sys.stderr is not None:
        print(message, file=sys.stderr)
    elif error and os.name == "nt":  # pragma: no cover - Windows 전용
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, "자동매매 대시보드", 0x10)


def main(argv: list[str] | None = None) -> int:
    from toss_trader.logsetup import configure_logging

    args = _parser().parse_args(argv)
    configure_logging(json_output=False, level=logging.ERROR, force=True)
    config = load_config(Path(args.config_dir))
    try:
        match args.command:
            case "status":
                return cmd_status(config)
            case "stop":
                return cmd_stop(config)
            case "resume":
                return cmd_resume(config, args.confirm)
            case "mode":
                return cmd_mode(config, args.mode)
            case "pending":
                return cmd_pending(config)
            case "evidence":
                return cmd_evidence(config, args.date)
            case "approve":
                return cmd_approve(config, args.id, True)
            case "reject":
                return cmd_approve(config, args.id, False)
            case "classify":
                return cmd_classify(config, args.id, args.kind)
            case "check":
                return asyncio.run(_cmd_check(config, args.symbols))
            case "dashboard":
                from toss_trader.dashboard.server import ensure_running, serve

                if args.ensure:
                    code, message = ensure_running(args.port, Path(args.config_dir), open_browser=not args.no_browser)
                    _say(message, error=code != 0)
                    return code
                return serve(config, port=args.port, config_dir=Path(args.config_dir), open_browser=not args.no_browser)
            case "path-check":
                return asyncio.run(path_check(config, confirm=(lambda _t: True) if args.yes else None,
                                              config_dir=Path(args.config_dir)))
    except MissingSecretsError as e:
        print(f"오류: {e}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
