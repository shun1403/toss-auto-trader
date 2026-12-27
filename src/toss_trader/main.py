"""트레이더 서비스 (계획서 5.1·13절). NSSM으로 Windows 서비스 등록해 상시 실행한다.

    uv run python -m toss_trader.main [--mode observe|paper|approve|auto]

- 시작: `state/trader.lock` 파일 락(못 잡으면 종료) → 원장 초기화 → REST 재동기화 → 대사.
- 매 초 `tick()`: 하트비트, 긴급정지 요청 처리, 승인 처리, 시각별 작업, 1분마다 자동 중지 조건 점검.
- 판단은 `schedule.decision_times`의 시각마다 한다(기본은 15:00 한 번). 판단마다
  7분 전 미체결 매수 취소·지난 승인 요청 마감 → 5분 전 대사 → 판단. 앞 판단의 주문이 안 됐거나(미체결·승인 마감·
  위험 게이트 거부) 취소돼도 다음 판단 시각에 다시 판단한다. 15:10 승인 마감, 15:15 미체결 매수 취소, 15:20 대사.
- 실시간 체결(`on_trade`): 시세 캐시, 장중 손절 감시, (페이퍼) 페이퍼 브로커 체결 시뮬레이션.
- 분석 작업(news·market·forecast) 결과는 읽기만 한다. 없거나 오래되면 해당 근거 "실패" → 매수 안 함.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from toss_trader import capital
from toss_trader.approval import ApprovalQueue
from toss_trader.config import Config, Mode, paper_only_block_reason
from toss_trader.evidence import Decision, Dossier, EvidenceInputs, decide, save_dossier
from toss_trader.execution import Executor, IntentState, OPEN_STATES, OrderPort
from toss_trader.insights.events import EventCheck, EventsFileError, check_events, load_events
from toss_trader.insights.reader import read_insight
from toss_trader.kill_switch import HealthInputs, KillSwitch, evaluate_auto_halts
from toss_trader.ledger import Ledger, LedgerError
from toss_trader.logsetup import get_logger
from toss_trader.market_data import Quote
from toss_trader.money import round_to_tick
from toss_trader.notifier import Notifier
from toss_trader.reconciliation import AccountPort, Reconciler
from toss_trader.risk import DossierRef, HaltState, OrderRequest, RiskContext, SecurityState, SystemHealth, evaluate
from toss_trader.strategy import Signal, StopLossMonitor, make_signal

log = get_logger(__name__)
KST = ZoneInfo("Asia/Seoul")


class Gateway(Protocol):
    """트레이더가 쓰는 시장·종목 정보. 실제는 `TossGateway`, 테스트는 가짜."""

    async def quote(self, symbol: str) -> Quote: ...
    async def top_of_book(self, symbol: str) -> tuple[int | None, int | None]: ...
    async def price_limits(self, symbol: str) -> tuple[int, int] | None: ...
    async def security(self, symbol: str) -> tuple[SecurityState | None, list[str] | None, str]: ...
    async def commission_rate(self) -> Decimal | None: ...
    async def market_open(self, day: date) -> bool | None: ...
    def health(self) -> tuple[int, float | None, bool]: ...  # 연속 API 오류, 시계 오차, 403 여부


@dataclass
class _Job:
    at: time
    name: str
    fn: Callable[[], Any]


class TraderApp:
    def __init__(
        self,
        config: Config,
        ledger: Ledger,
        gateway: Gateway,
        port: OrderPort,
        account: AccountPort,
        *,
        mode: Callable[[], Mode],
        port_kind: str = "paper",
        now: Callable[[], datetime] = lambda: datetime.now(KST),
        config_dir: Path = Path("config"),
    ):
        self.cfg = config
        self.ledger = ledger
        self.gw = gateway
        self.mode = mode
        self.port_kind = port_kind
        self.now = now
        self.paths = config.app.paths
        self.config_dir = config_dir
        self.symbol = config.risk.whitelist[0]
        self.name = self.symbol
        self.notifier = Notifier(ledger)
        self.kill = KillSwitch(ledger, self.paths.kill_file)
        self.executor = Executor(ledger, port, now=now, on_halt=self._on_halt)
        self.approvals = ApprovalQueue(self.executor, self._reevaluate, schedule=config.strategy.schedule, now=now)
        self.commission = Decimal("0.00015")
        self.reconciler = Reconciler(ledger, account, self.executor, commission_rate=self.commission, now=now,
                                     on_halt=self._on_halt)
        self.stop_monitor = StopLossMonitor(
            stop_loss_pct=config.strategy.exit.stop_loss_pct,
            window=(config.risk.trading_window_start, config.risk.trading_window_end),
        )
        self.last_recon_ok = True
        sched = config.strategy.schedule
        self.jobs = [_Job(time(8, 0), "morning_reconcile", lambda: self.reconcile("0800"))]
        for t in sched.cycles():
            rt = _shift(t, -5)
            self.jobs += [
                _Job(_shift(t, -7), f"prepare_{t:%H%M}", self._prepare_cycle),
                _Job(rt, f"reconcile_{t:%H%M}", lambda trig=f"{rt:%H%M}": self.reconcile(trig)),
                _Job(t, f"decision_{t:%H%M}", self.run_decision),
            ]
        self.jobs += [
            _Job(sched.approval_deadline, "approval_deadline", self._expire_approvals),
            _Job(sched.cancel_open_orders_time, "cancel_open_buys", self._cancel_open_buys),
            _Job(time(15, 20), "post_close_reconcile", lambda: self.reconcile("1520")),
        ]
        self._done: set[tuple[date, str]] = set()
        self._last_minute: datetime | None = None
        self.restart_requested = False  # 전략 성향을 바꾼 뒤 설정을 다시 읽으려고 스스로 재시작(NSSM이 다시 띄움)
        # 페이퍼·관찰 모드에서 배정금을 늘릴 때 가상 계좌에 돈을 넣는 함수(실거래에서는 None: 실제 입금만 편입)
        self.paper_deposit: Callable[[int], None] | None = None

    # ------------------------------------------------------------ 시작·주기

    async def startup(self) -> None:
        self.ledger.ensure_initial(self.cfg.risk.initial_capital_krw)
        self.ledger.log_event("INFO", "TRADER_START", f"mode={self.mode().value}")
        self.notifier.info("TRADER_START", f"트레이더 시작 (모드 {self.mode().value})")
        blocked = paper_only_block_reason(self.cfg.strategy, self.mode())
        if blocked:  # 설정 파일의 모드는 페이퍼인데 CLI·실행 인자로 실거래 모드가 된 경우
            self.notifier.error("PAPER_ONLY_STRATEGY", f"{blocked}. 매수하지 않는다(매도는 그대로)")
        await self._refresh_commission()
        try:
            await self.executor.sync()
        except Exception as e:
            self.notifier.error("STARTUP_SYNC_FAILED", f"{type(e).__name__}: {e}")
        await self.reconcile("startup")
        now = self.now()
        for j in self.jobs:  # 이미 지난 오늘 작업은 다시 돌리지 않는다(재시작 시 15:00 판단 중복 방지)
            if now.timetz().replace(tzinfo=None) > j.at and j.name != "cancel_open_buys":
                self._done.add((now.date(), j.name))

    async def tick(self) -> None:
        now = self.now()
        self.ledger.set_state("heartbeat", now.isoformat())
        await self._handle_cancel_request()
        await self._handle_decide_now()
        await self._handle_sell_now()
        await self._handle_profile_request()
        await self._handle_capital_request()
        await self.approvals.process_granted()
        for j in self.jobs:
            key = (now.date(), j.name)
            if key not in self._done and now.timetz().replace(tzinfo=None) >= j.at:
                self._done.add(key)
                try:
                    r = j.fn()
                    if asyncio.iscoroutine(r):
                        await r
                except Exception as e:
                    log.exception("job_failed", job=j.name)
                    self.notifier.error(f"JOB_FAILED_{j.name.upper()}", f"{type(e).__name__}: {e}")
        if self._last_minute is None or now - self._last_minute >= timedelta(minutes=1):
            self._last_minute = now
            self._expire_approvals()
            await self._auto_halts()
            self._warn_events_file(now)

    async def on_trade(self, symbol: str, price: int, at: datetime) -> None:
        if self.cfg.strategy.entry.rule != "trend":
            return  # 돌파 매매는 장중 손절 대신 판단 시각마다 직전 M일 최저가 이탈을 본다(백테스트와 같은 규칙)
        pos = self.ledger.position(symbol)
        if pos.qty <= 0:
            return
        _, bid = await self.gw.top_of_book(symbol)
        sig = self.stop_monitor.on_price(symbol, price, at, qty=pos.qty,
                                         avg_cost=Decimal(pos.cost_basis_krw) / pos.qty, best_bid=bid)
        if sig:
            self.notifier.warn("STOP_LOSS_TRIGGERED", f"{symbol} {price:,} ≤ 손절선")
            await self.handle_signal(sig, dossier=None)

    # ------------------------------------------------------------ 판단 (decision_times마다)

    async def _prepare_cycle(self) -> None:
        """다음 판단 전에 앞 판단의 미체결 매수와 마감 지난 승인 요청을 정리한다(다시 판단할 수 있게)."""
        self._expire_approvals()
        n = await self.executor.cancel_open("BUY")
        if n:
            self.notifier.info("CYCLE_CANCEL", f"미체결 매수 {n}건 취소 → 다음 판단에서 다시 판단")

    async def run_decision(self) -> Dossier | None:
        now = self.now()
        if await self.gw.market_open(now.date()) is False:
            self.ledger.log_event("INFO", "MARKET_CLOSED", now.date().isoformat())
            return None
        await self._refresh_commission()
        inp = await self._evidence_inputs(now)
        dossier = decide(inp, self.cfg.strategy)
        did = save_dossier(self.ledger, dossier, self.paths.reports_dir)
        self.notifier.info("DECISION", f"{dossier.decision.value} {dossier.reason_codes or ''}".strip())
        sig = make_signal(dossier, did)
        if sig:
            await self.handle_signal(sig, dossier=DossierRef(did, dossier.symbol, dossier.decision.value,
                                                             dossier.decided_at))
        return dossier

    async def _evidence_inputs(self, now: datetime) -> EvidenceInputs:
        fresh = self.cfg.strategy.freshness
        quote = await self.gw.quote(self.symbol)
        ask, bid = await self.gw.top_of_book(self.symbol)
        sec, warnings, name = await self.gw.security(self.symbol)
        self.name = name or self.symbol
        if name:
            self.ledger.set_state("symbol_name", json.dumps({self.symbol: name}, ensure_ascii=False))
        pos = self.ledger.position(self.symbol)
        budget = await self._buy_budget()
        equity, _ = self._update_equity(quote.price if not quote.stale else None, now.date())
        return EvidenceInputs(
            now=now, symbol=self.symbol, name=self.name, quote=quote, best_ask=ask, best_bid=bid,
            market=read_insight(self.paths.insights_dir, "market", now.date(), now=now,
                                max_age_min=fresh.market_max_age_min),
            news=read_insight(self.paths.insights_dir, "news", now.date(), now=now,
                              max_age_min=fresh.news_max_age_min),
            forecast=read_insight(self.paths.insights_dir, "forecast", now.date(), now=now,
                                  max_age_min=self.cfg.risk.insight_max_age_min),
            events=self._events(now.date()),
            warnings=warnings,
            trading_suspended=sec.trading_suspended if sec else None,
            liquidation_trading=sec.liquidation_trading if sec else None,
            position_qty=pos.qty,
            avg_cost=Decimal(pos.cost_basis_krw) / pos.qty if pos.qty else None,
            buy_budget=budget,
            commission_rate=self.commission,
            recent_forecast_q90=self._recent_q90(),
            equity=equity,
            last_trade_date=self._last_trade_date(self.symbol),
            paper_only_blocked=paper_only_block_reason(self.cfg.strategy, self.mode()) is not None,
        )

    def _last_trade_date(self, symbol: str) -> date | None:
        """이 종목의 마지막 체결일(리밸런싱 최소 간격용). 읽을 수 없는 값이면 오늘로 본다(늘리지 않는 쪽)."""
        row = self.ledger.conn.execute("SELECT MAX(filled_at) FROM fills WHERE symbol=?", (symbol,)).fetchone()
        if not row or not row[0]:
            return None
        try:
            return datetime.fromisoformat(row[0]).astimezone(KST).date()
        except ValueError:
            return self.now().date()

    def _events(self, day: date) -> EventCheck:
        try:
            cal = load_events(self.config_dir / "events.toml")
        except EventsFileError as e:
            return EventCheck(None, [str(e)])
        return check_events(cal, day, max_age_days=self.cfg.strategy.veto.events_file_max_age_days)

    def _recent_q90(self) -> list[float]:
        import math

        out = []
        for (qj,) in self.ledger.conn.execute(
            "SELECT quantiles_json FROM forecasts WHERE status='OK' ORDER BY id DESC LIMIT 5"
        ).fetchall()[::-1]:
            qs = json.loads(qj or "null")
            if qs and len(qs) == 21:
                out.append(math.expm1(qs[18]))  # 0.9 분위수 (QUANTILES[18])
        return out

    async def _buy_budget(self) -> int | None:
        try:
            cash = await self.reconciler.account.cash_buying_power()
        except Exception:
            return None
        return self.ledger.buy_budget(cash, self.cfg.risk.cash_reserve_krw,
                                      self.executor.open_buy_reservation_krw(self.commission))

    # ------------------------------------------------------------ Signal → 위험 게이트 → 승인/제출

    async def handle_signal(self, sig: Signal, dossier: DossierRef | None) -> IntentState | None:
        mode = self.mode()
        if sig.action == "BUY" and self.ledger.get_state("buy_paused") == "1":
            self.ledger.log_event("INFO", "BUY_PAUSED", f"{sig.symbol} {sig.qty}@{sig.limit_price} 매수 일시정지 중이라 건너뜀")
            return None
        if mode is Mode.OBSERVE:
            self.ledger.log_event("INFO", "OBSERVE_SIGNAL", f"{sig.action} {sig.qty}@{sig.limit_price}")
            return None
        blocked = paper_only_block_reason(self.cfg.strategy, mode)
        if sig.action == "BUY" and blocked:  # 페이퍼 전용 전략은 실거래 모드에서 사지 않는다(매도는 막지 않는다)
            self.ledger.log_event("WARN", "PAPER_ONLY_STRATEGY", f"{sig.symbol} {sig.qty}@{sig.limit_price} 매수 건너뜀")
            self.notifier.error("PAPER_ONLY_STRATEGY", f"{blocked}. 매수하지 않는다(매도는 그대로)")
            return None
        if (mode is Mode.PAPER) != (self.port_kind == "paper"):
            self.notifier.error("MODE_PORT_MISMATCH",
                                f"모드 {mode.value}와 주문 경로 {self.port_kind}가 다르다 — 트레이더를 재시작하세요")
            return None
        iid = self.executor.create_intent(symbol=sig.symbol, side=sig.action, qty=sig.qty,
                                          limit_price=sig.limit_price, dossier_id=sig.dossier_id, reason=sig.reason)
        result = evaluate(OrderRequest(sig.symbol, sig.action, sig.qty, sig.limit_price, "LIMIT", iid),
                          await self.risk_context(sig.symbol, dossier), self.cfg.risk)
        if not result.approved or result.order is None:
            self.executor.set_state(iid, IntentState.REJECTED, risk_result_json=result.to_json())
            self.notifier.warn("RISK_REJECTED", f"{sig.action} {sig.symbol}: {[r.value for r in result.rejects]}")
            return IntentState.REJECTED
        self.executor.set_state(iid, IntentState.RISK_APPROVED, risk_result_json=result.to_json())
        if mode is Mode.APPROVE:
            self.approvals.request(result.order, result.to_json())
            return IntentState.AWAITING_USER
        return await self.executor.submit(result.order)

    async def _reevaluate(self, row: dict[str, Any]):
        dossier = None
        if row["side"] == "BUY":
            d = self.ledger.conn.execute(
                "SELECT e.id, e.symbol, e.decision, e.decided_at FROM signals s JOIN evidence_dossiers e "
                "ON e.id = s.dossier_id WHERE s.id=?", (row["signal_id"],)).fetchone()
            if d:
                dossier = DossierRef(d[0], d[1], d[2], datetime.fromisoformat(d[3]))
        return evaluate(OrderRequest(row["symbol"], row["side"], row["qty"], row["limit_price"], "LIMIT",
                                     row["intent_id"]), await self.risk_context(row["symbol"], dossier), self.cfg.risk)

    async def risk_context(self, symbol: str, dossier: DossierRef | None) -> RiskContext:
        now = self.now()
        today = now.date()
        quote = await self.gw.quote(symbol)
        sec, warnings, _ = await self.gw.security(symbol)
        pos = self.ledger.position(symbol)
        try:
            broker_cash: int | None = await self.reconciler.account.cash_buying_power()
            sellable: int | None = (await self.reconciler.account.holdings()).get(symbol, 0)
        except Exception:
            broker_cash = sellable = None
        reservation = self.executor.open_buy_reservation_krw(self.commission)
        budget = (self.ledger.buy_budget(broker_cash, self.cfg.risk.cash_reserve_krw, reservation)
                  if broker_cash is not None else None)
        equity, peak = self._update_equity(quote.price, today)
        errors, skew, forbidden = self.gw.health()
        open_rows = self.executor.intents_in(OPEN_STATES | {IntentState.AWAITING_USER, IntentState.USER_APPROVED})
        return RiskContext(
            mode=self.mode(), live_trading=self.cfg.app.live_trading, kill_active=self.kill.kill_active(),
            halt_state=self.kill.halt_state(today), now=now, market_open_today=await self.gw.market_open(today),
            price=quote.price if not quote.stale else None, price_at=quote.at, security=sec, warnings=warnings,
            price_limits=await self.gw.price_limits(symbol), commission_rate=self.commission,
            strategy_cash=self.ledger.strategy_cash(), broker_cash_buying_power=broker_cash, buy_budget=budget,
            position_qty=pos.qty, sellable_qty=sellable,
            held_symbols=[p.symbol for p in self.ledger.positions()],
            realized_pnl_today=self.ledger.realized_pnl_net_on(today), equity=equity, peak_equity=peak,
            open_orders=[(r["symbol"], r["side"]) for r in open_rows
                         if r["state"] not in (IntentState.AWAITING_USER, IntentState.USER_APPROVED)],
            orders_today=self._count_submitted(since=datetime.combine(today, time(0), KST)),
            order_attempts_last_minute=self._count_submitted(since=now - timedelta(minutes=1)),
            system=SystemHealth(
                reconciliation_ok=self.last_recon_ok, unknown_orders=self.executor.unknown_count(),
                consecutive_api_errors=errors, forbidden=forbidden,
                ip_changed=self.ledger.get_state("ip_changed") == "1", clock_skew_sec=skew,
            ),
            dossier=dossier,
        )

    def _count_submitted(self, since: datetime) -> int:
        return self.ledger.conn.execute(
            "SELECT COUNT(*) FROM order_intents WHERE submitted_at >= ?", (since.isoformat(),)).fetchone()[0]

    def _update_equity(self, price: int | None, today: date) -> tuple[int | None, int | None]:
        """평가 기준 자산(전략현금 + 보유×현재가)과 최고점을 daily_risk에 갱신한다."""
        if price is None:
            return None, None
        equity = self.ledger.strategy_cash() + sum(p.qty * price for p in self.ledger.positions())
        # 최고점은 가장 최근 기록에서 잇는다. 배정금을 바꾸면 그 기록을 새 기준으로 옮겨 적으므로(capital.apply_change)
        # 변경액이 낙폭이나 새 최고점으로 잡히지 않는다. 기록이 없으면 운용 원금에서 시작한다.
        base = self.ledger.capital_base()
        prev = self.ledger.recorded_peak_equity()
        peak = max(prev if prev is not None else base, equity)
        self.ledger.conn.execute(
            "INSERT INTO daily_risk(date, realized_pnl, peak_equity, equity, halt_state, capital_base) "
            "VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(date) DO UPDATE SET realized_pnl=excluded.realized_pnl, peak_equity=excluded.peak_equity, "
            "equity=excluded.equity, halt_state=excluded.halt_state, capital_base=excluded.capital_base, "
            "updated_at=excluded.updated_at",
            (today.isoformat(), self.ledger.realized_pnl_net_on(today), peak, equity,
             self.kill.halt_state(today).value, base),
        )
        return equity, peak

    # ------------------------------------------------------------ 주기 작업

    async def reconcile(self, trigger: str) -> bool:
        r = await self.reconciler.run(trigger)
        self.last_recon_ok = r.ok or r.deferred
        if r.ok:
            self.notifier.recovered("RECONCILIATION")
        return r.ok

    def _expire_approvals(self) -> None:
        for iid in self.approvals.expire_overdue():
            self.notifier.warn("APPROVAL_EXPIRED", f"intent={iid[:8]} 승인 마감 경과로 자동 거절")

    async def _cancel_open_buys(self) -> None:
        n = await self.executor.cancel_open("BUY")
        if n:
            self.notifier.info("EOD_CANCEL", f"미체결 매수 {n}건 취소")

    async def _handle_cancel_request(self) -> None:
        req = self.ledger.get_state("cancel_all_requested")
        if not req:
            return
        self.ledger.set_state("cancel_all_requested", None)
        n = await self.executor.cancel_open(side=None)
        self.notifier.warn("STOP_CANCEL_ALL", f"긴급정지 요청 처리: 미체결 {n}건 취소")

    async def _handle_sell_now(self) -> None:
        """대시보드 '지금 전량 매도'. 장중이고 미체결이 없을 때 보유 전량을 최우선 매수호가에 판다(위험 게이트는 그대로).

        `pause` 요청이면 이후 매수를 멈춘다(보유형이 바로 다시 사지 않게). 대시보드 '매수 다시 시작'으로 푼다.
        """
        raw = self.ledger.get_state("sell_now_requested")
        if not raw:
            return
        self.ledger.set_state("sell_now_requested", None)
        req = json.loads(raw)
        now = self.now()
        if (now - datetime.fromisoformat(req["at"])).total_seconds() > DECIDE_NOW_MAX_AGE_SEC:
            return
        if req.get("pause"):
            self.ledger.set_state("buy_paused", "1")
            self.notifier.info("BUY_PAUSED", "매수를 일시정지했습니다. 대시보드에서 '매수 다시 시작'으로 풉니다")
        t = now.timetz().replace(tzinfo=None)
        qty = self.ledger.position(self.symbol).qty
        skip = None
        if self.mode() is Mode.OBSERVE:
            skip = "관찰 모드에서는 주문하지 않습니다"
        elif not self.cfg.risk.trading_window_start <= t <= self.cfg.risk.trading_window_end:
            skip = (f"지금 매도는 장중 {self.cfg.risk.trading_window_start:%H:%M}~"
                    f"{self.cfg.risk.trading_window_end:%H:%M}에만 됩니다")
        elif qty <= 0:
            skip = "팔 보유 종목이 없습니다"
        elif self.executor.intents_in(set(OPEN_STATES) | {IntentState.AWAITING_USER, IntentState.USER_APPROVED}):
            skip = "미체결·승인 대기 주문이 있어 매도하지 않았습니다. 정리된 뒤 다시 누르세요"
        bid = None if skip else (await self.gw.top_of_book(self.symbol))[1]
        if skip is None and bid is None:
            skip = "호가가 없어 매도하지 않았습니다"
        if skip:
            self.notifier.warn("SELL_NOW_SKIPPED", skip)
            return
        px = round_to_tick(bid, is_etf=True, direction="down")  # type: ignore[arg-type]
        self.notifier.info("SELL_NOW", f"지금 전량 매도: {self.symbol} {qty}주 @ {px:,}원")
        await self.handle_signal(Signal(self.symbol, "SELL", qty, px, None, "MANUAL_SELL"), None)

    async def _handle_decide_now(self) -> None:
        """대시보드 '지금 판단하기'. 거래 시간 안이고 미체결·승인 대기 주문이 없을 때만 바로 판단한다."""
        req = self.ledger.get_state("decide_now_requested")
        if not req:
            return
        self.ledger.set_state("decide_now_requested", None)
        now = self.now()
        if (now - datetime.fromisoformat(req)).total_seconds() > DECIDE_NOW_MAX_AGE_SEC:
            return  # 트레이더가 꺼져 있던 동안의 오래된 요청
        t = now.timetz().replace(tzinfo=None)
        start, end = self.cfg.risk.trading_window_start, self.cfg.strategy.schedule.approval_deadline
        if not start <= t < end:
            self.notifier.warn("DECIDE_NOW_SKIPPED", f"지금 판단하기는 장중 {start:%H:%M}~{end:%H:%M}에만 됩니다")
            return
        if self.executor.intents_in(set(OPEN_STATES) | {IntentState.AWAITING_USER, IntentState.USER_APPROVED}):
            self.notifier.warn("DECIDE_NOW_SKIPPED", "미체결·승인 대기 주문이 있어 다음 정규 판단을 기다립니다")
            return
        await self.reconcile(f"manual{t:%H%M}")
        await self.run_decision()

    async def _handle_profile_request(self) -> None:
        """대시보드 '전략 성향'. 페이퍼·관찰 모드이고 미체결·승인 대기 주문이 없을 때만 설정을 바꾸고 재시작한다."""
        from toss_trader.profiles import apply_profile

        raw = self.ledger.get_state("profile_requested")
        if not raw:
            return
        self.ledger.set_state("profile_requested", None)
        req = json.loads(raw)
        if (self.now() - datetime.fromisoformat(req["at"])).total_seconds() > DECIDE_NOW_MAX_AGE_SEC:
            return
        if self.mode() not in (Mode.PAPER, Mode.OBSERVE):
            self.notifier.warn("PROFILE_SKIPPED", "실거래 모드에서는 관리자 창의 set_profile.py로만 바꿀 수 있습니다")
            return
        if self.executor.intents_in(set(OPEN_STATES) | {IntentState.AWAITING_USER, IntentState.USER_APPROVED}):
            self.notifier.warn("PROFILE_SKIPPED", "미체결·승인 대기 주문이 있어 성향을 바꾸지 않았습니다. 정리된 뒤 다시 누르세요")
            return
        try:
            lines = apply_profile(self.config_dir, req["profile"], mode=self.mode())
        except Exception as e:
            self.notifier.error("PROFILE_FAILED", f"{type(e).__name__}: {e} — 관리자 창에서 set_profile.py를 실행하세요")
            return
        self.ledger.log_event("INFO", "PROFILE_CHANGED", " / ".join(lines))
        self.notifier.info("PROFILE_CHANGED", f"{lines[0]} — 트레이더를 다시 시작합니다")
        self.restart_requested = True

    async def _handle_capital_request(self) -> None:
        """대시보드 '운용 자금 늘리기·줄이기'. 대사를 다시 한 뒤, 계좌에 그 돈이 실제로 있을 때만 원장에 적는다."""
        raw = self.ledger.get_state(capital.REQUEST_KEY)
        if not raw:
            return
        self.ledger.set_state(capital.REQUEST_KEY, None)
        now = self.now()
        rid = None
        try:
            req = capital.parse_request(raw)
            rid = req.id
            if (now - req.at).total_seconds() > capital.REQUEST_MAX_AGE_SEC:
                raise capital.CapitalRequestError("요청한 지 오래돼 처리하지 않았습니다. 다시 요청하세요.")
            ok, message = True, await self._apply_capital(req, now)
        except (capital.CapitalRequestError, LedgerError) as e:
            ok, message = False, str(e)
        except Exception as e:  # 판단할 수 없으면 바꾸지 않는다
            log.exception("capital_request_failed")
            ok, message = False, f"처리 중 오류가 나서 바꾸지 않았습니다 ({type(e).__name__})"
        self.ledger.set_state(capital.RESULT_KEY, json.dumps(
            {"id": rid, "ok": ok, "message": message, "at": now.isoformat()}, ensure_ascii=False))
        if ok:
            self.notifier.info("CAPITAL_CHANGED", message)
        else:
            self.ledger.log_event("WARN", "CAPITAL_REJECTED", message)
            self.notifier.warn("CAPITAL_REJECTED", f"운용 자금을 바꾸지 않았습니다: {message}")

    async def _apply_capital(self, req: capital.CapitalRequest, now: datetime) -> str:
        fail = capital.CapitalRequestError
        virtual = self.port_kind == "paper"
        if virtual != (self.mode() in (Mode.PAPER, Mode.OBSERVE)):
            raise fail("운영 모드를 바꾼 뒤 트레이더를 아직 재시작하지 않았습니다. 재시작한 뒤 다시 요청하세요.")
        if not await self.reconcile("capital"):  # 방금 들어온 입금도 여기서 격리로 잡힌다
            raise fail("원장과 계좌가 맞지 않습니다(대사 불일치). 원인을 해결한 뒤 다시 요청하세요.")
        try:
            broker_cash = await self.reconciler.account.cash_buying_power()
        except Exception as e:
            raise fail(f"계좌 현금을 확인하지 못했습니다 ({type(e).__name__}).") from e
        today = now.date()
        quote = await self.gw.quote(self.symbol)
        self._update_equity(quote.price if not quote.stale else None, today)  # 시세가 최신이면 평가부터 맞춘다
        reservation = self.executor.open_buy_reservation_krw(self.commission)
        cash0, base0, outside0 = (self.ledger.strategy_cash(), self.ledger.capital_base(),
                                  self.ledger.excluded_external_cash_krw())
        proportional = self.cfg.risk.max_drawdown_pct is not None
        common = dict(today=today, at=now.isoformat(), proportional=proportional,
                      halt_state=self.kill.halt_state(today).value)
        if req.kind == "in":
            short = req.amount - outside0
            if short > 0 and not virtual:
                raise fail(f"계좌에 운용하지 않는 돈이 {outside0:,}원뿐입니다. 토스 앱에서 이 계좌로 {short:,}원 이상 "
                           f"입금한 뒤 다시 요청하세요.")
            if short > 0:
                if self.paper_deposit is None:
                    raise fail("가상 계좌에 입금할 수 없습니다(트레이더 재시작 필요).")
                self.paper_deposit(short)
                self.ledger.quarantine_deposit(short, "페이퍼 가상 입금 (대시보드 운용 자금 늘리기)")
                broker_cash += short
            # 운용 자금은 실제 계좌 현금 + 보유를 넘을 수 없다: 편입 뒤의 전략 현금을 계좌 현금이 전부 뒷받침해야 한다
            need = cash0 + req.amount - reservation
            if broker_cash < need - self.reconciler._shortfall_tolerance(reservation):
                raise fail(f"계좌 현금({broker_cash:,}원)이 편입 뒤 전략 현금({need:,}원)보다 적습니다.")
            with self.ledger.tx():  # 불변식이 깨지면 변경까지 되돌린다
                capital.apply_change(self.ledger, "in", req.amount,
                                     "대시보드 운용 자금 늘리기" + (" (페이퍼 가상 입금)" if short > 0 else ""), **common)
                self.ledger.check_invariant()
        else:
            free = cash0 - reservation
            if req.amount > free:
                held = " 나머지는 주식으로 보유 중이며 자동으로 팔지 않습니다. 먼저 매도한 뒤 다시 요청하세요." \
                    if self.ledger.positions() else ""
                raise fail(f"줄일 수 있는 현금이 {max(free, 0):,}원뿐입니다 (전략 현금 {cash0:,}원"
                           + (f" − 미체결 매수 예약 {reservation:,}원" if reservation else "") + f").{held}")
            equity = self.ledger.conn.execute("SELECT equity FROM daily_risk ORDER BY date DESC LIMIT 1").fetchone()
            known = equity[0] if equity else cash0 + sum(p.cost_basis_krw for p in self.ledger.positions())
            if known - req.amount < capital.MIN_REMAINING_EQUITY_KRW:
                raise fail(f"운용 자금을 0원으로 만들 수는 없습니다. {capital.MIN_REMAINING_EQUITY_KRW:,}원 이상은 "
                           f"남겨 주세요(전부 멈추려면 긴급정지를 쓰세요).")
            with self.ledger.tx():
                capital.apply_change(self.ledger, "out", req.amount, "대시보드 운용 자금 줄이기",
                                     reserved_krw=reservation, **common)
                self.ledger.check_invariant()
        word = "늘렸습니다" if req.kind == "in" else "줄였습니다"
        return (f"운용 자금을 {req.amount:,}원 {word}: 운용 원금 {base0:,} → {self.ledger.capital_base():,}원, "
                f"전략 현금 {cash0:,} → {self.ledger.strategy_cash():,}원, "
                f"운용하지 않는 돈 {self.ledger.excluded_external_cash_krw():,}원")

    def _warn_events_file(self, now: datetime) -> None:
        """이벤트 일정 파일이 만료됐거나 곧 만료되면 하루 한 번 알린다(만료되면 신규 매수가 막힌다)."""
        from toss_trader.insights.events import events_file_status

        today = now.date().isoformat()
        if self.ledger.get_state("events_warned_on") == today:
            return
        st = events_file_status(self.config_dir / "events.toml", now.date(),
                                max_age_days=self.cfg.strategy.veto.events_file_max_age_days)
        if st.level == "ok":
            return
        self.ledger.set_state("events_warned_on", today)
        self.notifier.warn("EVENTS_FILE_EXPIRING" if st.level == "expiring" else "EVENTS_FILE_EXPIRED", st.message)

    async def _auto_halts(self) -> None:
        today = self.now().date()
        quote = await self.gw.quote(self.symbol)
        if quote.price is not None and quote.at is not None:  # 대시보드 보유 종목 카드용(API 없이 읽음)
            self.ledger.set_state("last_quote", json.dumps(
                {"symbol": self.symbol, "price": quote.price, "at": quote.at.isoformat(), "stale": quote.stale}))
        equity, peak = self._update_equity(quote.price if not quote.stale else None, today)
        errors, skew, forbidden = self.gw.health()
        unknown = self.executor.intents_in({IntentState.UNKNOWN})
        oldest = None
        if unknown:
            oldest = max((self.now() - datetime.fromisoformat(r["submitted_at"])).total_seconds() for r in unknown)
        in_window = self.cfg.risk.trading_window_start <= self.now().timetz().replace(tzinfo=None) <= \
            self.cfg.risk.trading_window_end
        h = HealthInputs(
            realized_pnl_today=self.ledger.realized_pnl_net_on(today), equity=equity, peak_equity=peak,
            consecutive_api_errors=errors, price_delayed=in_window and quote.stale and bool(self.ledger.positions()),
            clock_skew_sec=skew, reconciliation_ok=self.last_recon_ok, oldest_unknown_age_sec=oldest,
            order_attempts_last_minute=self._count_submitted(self.now() - timedelta(minutes=1)),
            ip_changed=self.ledger.get_state("ip_changed") == "1", forbidden=forbidden,
        )
        active = evaluate_auto_halts(h, self.cfg.risk)
        for state, reason in active:
            self.kill.escalate(state, reason, today)
        self.kill.auto_recover(active, self.now())  # 일시적 원인의 매수 중지는 원인이 사라지면 스스로 풀림

    async def _on_halt(self, state: HaltState, reason: str) -> None:
        self.kill.escalate(state, reason, self.now().date())

    async def _refresh_commission(self) -> None:
        rate = await self.gw.commission_rate()
        if rate is not None:
            self.commission = rate
            self.reconciler.rate = rate


def _shift(t: time, minutes: int) -> time:
    return (datetime.combine(date(2000, 1, 1), t) + timedelta(minutes=minutes)).time()


def restore_paper_state(paper: Any, executor: Executor) -> int:
    """페이퍼 모드 재시작: 가상 잔고를 원장(전략 현금·보유)으로 되살리고, 사라진 페이퍼 주문은 취소로 정리한다.

    페이퍼 브로커는 메모리에만 있으므로 서비스 재시작·재부팅 뒤 이렇게 맞추지 않으면 대사가 어긋나 매수가 멈춘다.
    이미 체결된 부분은 원장에 남아 있으므로 그대로다.
    """
    ledger = executor.ledger
    # 가상 계좌 현금 = 전략 현금 + 운용하지 않는 돈(줄여 둔 돈). 실계좌처럼 그 돈도 계좌 안에 있다.
    paper.restore(ledger.strategy_cash() + ledger.excluded_external_cash_krw(),
                  {p.symbol: p.qty for p in ledger.positions()})
    stale = executor.intents_in(OPEN_STATES)
    for row in stale:
        executor.set_state(row["intent_id"], IntentState.CANCELED,
                           risk_result_json=json.dumps({"paper_restart": "재시작으로 페이퍼 미체결 주문 소멸"},
                                                       ensure_ascii=False))
    ledger.conn.execute("UPDATE broker_orders SET status='CANCELED' WHERE status IN ('PENDING','PARTIAL_FILLED')")
    if stale:
        ledger.add_alert("INFO", "PAPER_RESTART", f"재시작으로 페이퍼 미체결 주문 {len(stale)}건을 취소로 정리")
    return len(stale)


# ---------------------------------------------------------------- 실제 연결


BOOK_MAX_AGE_SEC = 5
DECIDE_NOW_MAX_AGE_SEC = 120


class TossGateway:
    def __init__(self, client: Any, cache: Any, symbol_names: dict[str, str] | None = None):
        self.c = client
        self.cache = cache
        self._calendar: dict[date, bool] = {}
        self._forbidden = False

    def mark_forbidden(self, _reason: str) -> None:
        self._forbidden = True

    async def quote(self, symbol: str) -> Quote:
        return await self.cache.get_quote(symbol)

    async def top_of_book(self, symbol: str) -> tuple[int | None, int | None]:
        # 실시간(WS) 호가가 5초 안쪽이면 그대로 쓴다. 체결마다 REST를 부르면 호출 한도에 걸려 API 오류가 쌓인다.
        book = self.cache.orderbook(symbol)
        if book and (datetime.now(KST) - book.at).total_seconds() <= BOOK_MAX_AGE_SEC:
            return book.best_ask, book.best_bid
        try:
            ob = await self.c.get_orderbook(symbol)
            return ob.best_ask, ob.best_bid
        except Exception:
            return (book.best_ask, book.best_bid) if book else (None, None)

    async def price_limits(self, symbol: str) -> tuple[int, int] | None:
        try:
            pl = await self.c.get_price_limits(symbol)
            return pl.lower_limit, pl.upper_limit
        except Exception:
            return None

    async def security(self, symbol: str) -> tuple[SecurityState | None, list[str] | None, str]:
        try:
            info = await self.c.get_stock(symbol)
            warns = [w.message or w.type or "?" for w in await self.c.get_warnings(symbol)]
        except Exception:
            return None, None, symbol
        return (SecurityState(info.security_type, info.leverage_factor, info.trading_suspended,
                              info.liquidation_trading, info.listing_status), warns, info.name or symbol)

    async def commission_rate(self) -> Decimal | None:
        try:
            return (await self.c.get_commissions()).commission_rate
        except Exception:
            return None

    async def market_open(self, day: date) -> bool | None:
        if day not in self._calendar:
            try:
                for d in await self.c.get_market_calendar("KR"):
                    self._calendar[d.date] = d.is_open
            except Exception:
                return None
        return self._calendar.get(day)

    def health(self) -> tuple[int, float | None, bool]:
        return self.c.consecutive_errors, self.c.clock_skew_sec, self._forbidden


async def run_service(config: Config, config_dir: Path, mode_arg: str | None) -> int:  # pragma: no cover - 운영 진입점
    from filelock import FileLock, Timeout

    from toss_trader.config import load_secrets
    from toss_trader.control import CLI_MODES
    from toss_trader.live_broker import LiveOrderAdapter
    from toss_trader.market_data import MarketDataCache, dispatch_forever, parse_ws_message
    from toss_trader.models import Order
    from toss_trader.paper_broker import PaperBroker
    from toss_trader.reconciliation import ClientAccount, PaperAccount
    from toss_trader.runtime import open_runtime
    from toss_trader.ws_client import WsClient, build_subscriptions

    paths = config.app.paths
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(paths.lock_file))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        print("다른 트레이더가 실행 중이다(state/trader.lock).", file=sys.stderr)
        return 3
    ledger = Ledger.open(paths.db_path)
    ledger.ensure_initial(config.risk.initial_capital_krw)  # 첫 실행: restore_paper_state가 원장 현금을 읽기 전에 필요

    if mode_arg == Mode.AUTO.value and config.app.mode is not Mode.AUTO:
        print("auto 모드는 config/app.toml로만 켤 수 있다.", file=sys.stderr)
        return 2

    def mode() -> Mode:
        override = ledger.get_state("mode")  # CLI `mode` 명령이 최우선
        if override in CLI_MODES:
            return Mode(override)
        return Mode(mode_arg) if mode_arg else config.app.mode

    secrets = load_secrets(env_file=paths.secrets_file)
    gw_holder: dict[str, TossGateway] = {}
    async with open_runtime(config, secrets, on_forbidden=lambda r: gw_holder["gw"].mark_forbidden(r)) as rt:
        client = rt.client
        if client.account_seq is None:
            from toss_trader.checks import select_account

            client.account_seq = select_account(await client.get_accounts()).account_seq
        cache = MarketDataCache(fetch_prices=client.get_prices, max_age_sec=config.risk.price_max_age_sec)
        gw = gw_holder["gw"] = TossGateway(client, cache)
        paper = None
        if mode() in (Mode.PAPER, Mode.OBSERVE):
            paper = PaperBroker(commission_rate=(await gw.commission_rate()) or Decimal("0.00015"),
                                initial_cash=config.risk.initial_capital_krw)
            port: Any = paper
            account: Any = PaperAccount(paper)
        else:
            port = LiveOrderAdapter(client, live_trading=config.app.live_trading, armed_file=paths.live_armed_file,
                                    mode=mode)
            account = ClientAccount(client)
        app = TraderApp(config, ledger, gw, port, account, mode=mode, config_dir=config_dir,
                        port_kind="paper" if paper is not None else "live")
        if paper is not None:
            app.paper_deposit = paper.deposit
            restore_paper_state(paper, app.executor)
            paper.listeners.append(lambda o: asyncio.get_running_loop().create_task(app.executor.on_order_update(o)))
        await app.startup()

        ws = WsClient(config.app.api.ws_url, token_provider=rt.client._tokens.get_token,
                      subscriptions=build_subscriptions(config.risk.whitelist, client.account_seq),
                      on_reconnect=app.executor.sync, on_forbidden=gw.mark_forbidden)

        async def on_order(payload: dict[str, Any]) -> None:
            if paper is None:
                await app.executor.on_order_update(Order.model_validate(payload))

        async def trade_tap() -> None:
            while True:
                msg = await tap.get()
                try:  # 잘못된 프레임 하나로 이 작업이 죽으면 시세·주문 이벤트가 모두 멈춘다
                    ev = parse_ws_message(msg)
                    if ev.kind == "orderbook" and ev.symbol and paper is not None:
                        paper.on_orderbook(ev.symbol, ev.best_ask, ev.best_bid)
                    if ev.kind == "trade" and ev.symbol and ev.price is not None:
                        if paper is not None:
                            volume = (msg.get("data") or {}).get("volume") or 1
                            paper.on_trade(ev.symbol, ev.price, int(Decimal(str(volume))))
                        await app.on_trade(ev.symbol, ev.price, ev.at or datetime.now(KST))
                except Exception as e:
                    log.warning("ws_trade_tap_error", error=f"{type(e).__name__}: {e}")
                await main_q.put(msg)

        tap, main_q = ws.queue, asyncio.Queue()
        tasks = [asyncio.create_task(ws.run()), asyncio.create_task(trade_tap()),
                 asyncio.create_task(dispatch_forever(main_q, cache, on_order))]
        try:
            while not app.restart_requested:
                await app.tick()
                await asyncio.sleep(1)
            print("전략 성향을 바꿔 다시 시작한다(NSSM이 다시 띄움).", file=sys.stderr)
        finally:
            await ws.stop()
            for t in tasks:
                t.cancel()
            lock.release()


def main(argv: list[str] | None = None) -> int:  # pragma: no cover
    from toss_trader.config import load_config
    from toss_trader.logsetup import configure_logging

    p = argparse.ArgumentParser(prog="toss-trader-service")
    p.add_argument("--config-dir", default="config")
    p.add_argument("--mode", choices=[m.value for m in Mode], default=None)
    args = p.parse_args(argv)
    config = load_config(args.config_dir)
    configure_logging(log_file=config.app.paths.logs_dir / "trader.log", level=config.app.log_level)
    return asyncio.run(run_service(config, Path(args.config_dir), args.mode))


if __name__ == "__main__":
    raise SystemExit(main())
