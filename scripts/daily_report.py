"""일일 리포트 (계획서 Task 15·18). 평일 16:00 실행 → reports/daily/YYYYMMDD.md

Claude 정기 점검(16:10)이 이 파일을 읽는다. 계좌번호·토큰은 넣지 않는다.
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from toss_trader.config import Config, load_config
from toss_trader.insights.events import EventsFileError, check_events, load_events
from toss_trader.ledger import Ledger

KST = ZoneInfo("Asia/Seoul")


def _rows(ledger: Ledger, sql: str, *args) -> list[tuple]:
    return ledger.conn.execute(sql, args).fetchall()


def build_report(ledger: Ledger, config: Config, day: date, config_dir: Path) -> str:
    d = day.isoformat()
    L: list[str] = [f"# 일일 리포트 {d}", ""]

    # 모드·중지
    L += ["## 상태", ""]
    L.append(f"- 모드: {ledger.get_state('mode') or config.app.mode.value} · live_trading={config.app.live_trading}")
    L.append(f"- 중지 상태: {ledger.get_state('halt_state') or 'NONE'} {ledger.get_state('halt_reason') or ''}".rstrip())
    halts = _rows(ledger, "SELECT created_at, code, message FROM system_events WHERE substr(created_at,1,10)=? AND "
                          "code IN ('HALT_ALL','HALT_BUY','HALT_BUY_TODAY','RESUMED') ORDER BY id", d)
    for t, code, msg in halts:
        L.append(f"  - {t[11:16]} {code} {msg}")

    # 근거 카드
    L += ["", "## 근거 카드", ""]
    dossiers = _rows(ledger, "SELECT decided_at, decision, layers_json, reason_codes FROM evidence_dossiers "
                             "WHERE substr(decided_at,1,10)=? ORDER BY id", d)
    if not dossiers:
        L.append("- **근거 카드 없음** (휴장일이 아니면 이상)")
    for t, decision, layers_json, reasons in dossiers:
        layers = json.loads(layers_json)
        marks = []
        for k in ("L1", "L2", "L3", "V1", "V2", "V3"):
            lay = layers.get(k)
            if lay:
                mark = "shadow" if lay["status"] == "shadow" else {True: "통과", False: "실패", None: "데이터없음"}[lay["passed"]]
                marks.append(f"{k} {mark}")
        L.append(f"- {t[11:16]} **{decision}** · {' / '.join(marks)} · 사유 {json.loads(reasons) or '-'}")

    # 뉴스
    L += ["", "## 뉴스 위험도", ""]
    news = _rows(ledger, "SELECT run_at, model, market_risk, status, summary, drivers_json, usage_json FROM "
                         "news_assessments WHERE substr(run_at,1,10)=? ORDER BY id", d)
    in_tok = out_tok = 0
    for run_at, model, risk, status, summary, drivers, usage in news:
        u = json.loads(usage or "{}")
        in_tok += u.get("input_tokens", 0)
        out_tok += u.get("output_tokens", 0)
        ids = sorted({e for dr in json.loads(drivers or "[]") for e in dr.get("evidence_ids", [])})
        L.append(f"- {run_at[11:16]} {status} {risk or '-'} — {summary or ''} [{', '.join(ids)}] ({model})")
        for nid in ids[:5]:
            r = ledger.conn.execute("SELECT title, url FROM news_items WHERE news_id=?", (nid,)).fetchone()
            if r:
                L.append(f"  - {nid}: {r[0]} <{r[1]}>")
    if not news:
        L.append("- 뉴스 분석 없음")
    L.append(f"- LLM 사용량: 입력 {in_tok:,} / 출력 {out_tok:,} 토큰")

    # Timestral
    L += ["", "## Timestral 예측", ""]
    fc = _rows(ledger, "SELECT run_at, status, model_size, quantiles_json, error FROM forecasts ORDER BY id DESC LIMIT 6")
    today_fc = [r for r in fc if r[0][:10] == d]
    for run_at, status, size, qj, err in today_fc:
        if status == "OK":
            q = json.loads(qj)
            L.append(f"- 오늘 {size}: 5일 중앙값 {math.expm1(q[10]):+.2%}, q10 {math.expm1(q[2]):+.2%}, "
                     f"q90 {math.expm1(q[18]):+.2%}")
        else:
            L.append(f"- 오늘 예측 실패: {err}")
    if not today_fc:
        L.append("- 오늘 예측 없음")
    if len(fc) >= 6 and fc[5][1] == "OK":
        old_q = json.loads(fc[5][3])
        snap = ledger.conn.execute("SELECT raw_json FROM market_snapshots WHERE date<=? ORDER BY date DESC LIMIT 1",
                                   (d,)).fetchone()
        L.append(f"- 5회 전 예측({fc[5][0][:10]}) 80% 구간: {math.expm1(old_q[2]):+.2%} ~ {math.expm1(old_q[18]):+.2%}"
                 + (f" · 최근 종가 {json.loads(snap[0]).get('etf_last_close')}" if snap else ""))

    # 주문·체결·손익
    L += ["", "## 주문·체결", ""]
    intents = _rows(ledger, "SELECT substr(intent_id,1,8), side, symbol, qty, limit_price, state, approved_by FROM "
                            "order_intents WHERE substr(created_at,1,10)=? ORDER BY created_at", d)
    for row in intents:
        L.append(f"- {row[0]} {row[1]} {row[2]} {row[3]}주 @ {row[4]:,} → {row[5]}" + (f" (승인 {row[6]})" if row[6] else ""))
    if not intents:
        L.append("- 주문 없음")
    for oid, side, dq, amt, fee, tax, t in _rows(
        ledger, "SELECT order_id, side, qty_delta, amount_delta, commission_delta, tax_delta, filled_at FROM fills "
                "WHERE substr(filled_at,1,10)=? ORDER BY id", d):
        L.append(f"  - 체결 {t[11:19]} {side} {dq}주 {amt:,}원 수수료 {fee} 세금 {tax} ({oid})")
    L += ["", "## 손익", ""]
    L.append(f"- 오늘 확정손익: {ledger.realized_pnl_net_on(day):,}원")
    L.append(f"- 전략 현금: {ledger.strategy_cash():,}원 · 누적 비용 {ledger.total_costs_krw():,}원")
    for p in ledger.positions():
        L.append(f"- 보유 {p.symbol} {p.qty}주 · 매입원가 {p.cost_basis_krw:,}원")
    dr = ledger.conn.execute("SELECT equity, peak_equity FROM daily_risk WHERE date=?", (d,)).fetchone()
    if dr:
        L.append(f"- 평가 자산 {dr[0]:,}원 · 최고점 {dr[1]:,}원 · 낙폭 {dr[1] - dr[0]:,}원")
    q = ledger.unclassified_quarantine()
    if q:
        L.append(f"- **분류 필요한 격리 입금**: " + ", ".join(f"#{i} {a:,}원" for i, a in q))

    # 대사·경고
    L += ["", "## 대사", ""]
    for t, trig, ok, diffs in _rows(ledger, "SELECT created_at, trigger, ok, diffs_json FROM reconciliation_runs "
                                            "WHERE substr(created_at,1,10)=? ORDER BY id", d):
        L.append(f"- {t[11:16]} {trig}: {'OK' if ok else '불일치'}" + ("" if ok else f" {diffs}"))
    L += ["", "## 경고·오류", ""]
    alerts = _rows(ledger, "SELECT created_at, level, code, message FROM alerts WHERE substr(created_at,1,10)=? AND "
                           "level IN ('WARN','ERROR','CRITICAL') ORDER BY id", d)
    for t, level, code, msg in alerts:
        L.append(f"- {t[11:16]} {level} {code}: {msg}")
    if not alerts:
        L.append("- 없음")
    ip = [a for a in alerts if "IP" in a[2] or "IP" in a[3]]
    L.append(f"- 공인 IP 변경: {'있음' if ip else '없음'} (현재 기록 {ledger.get_state('public_ip') or '-'})")

    # 다음 거래일 이벤트
    L += ["", "## 다음 거래일 이벤트", ""]
    nxt = day + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    try:
        ev = check_events(load_events(config_dir / "events.toml"), nxt,
                          max_age_days=config.strategy.veto.events_file_max_age_days)
        if ev.blocked is None:
            L.append(f"- {nxt}: **이벤트 일정 파일 노후 — 갱신 필요** ({'; '.join(ev.reasons)})")
        else:
            L.append(f"- {nxt}: {'신규 매수 금지 — ' + '; '.join(ev.reasons) if ev.blocked else '해당 없음'}"
                     + (f" · 다음 일정 {ev.next_event[0]} {ev.next_event[1]}" if ev.next_event else ""))
    except EventsFileError as e:
        L.append(f"- 이벤트 일정 파일 오류: {e}")
    return "\n".join(L) + "\n"


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--config-dir", default="config")
    p.add_argument("--date", default=None)
    args = p.parse_args()
    config = load_config(args.config_dir)
    day = date.fromisoformat(args.date) if args.date else datetime.now(KST).date()
    ledger = Ledger.open(config.app.paths.db_path)
    text = build_report(ledger, config, day, Path(args.config_dir))
    out = config.app.paths.reports_dir / "daily" / f"{day:%Y%m%d}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(f"리포트: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
