"""대시보드 미리보기: 예시 데이터를 임시 폴더에 만들고 대시보드를 띄운다(실제 DB·API는 건드리지 않음).

    uv run python scripts/demo_dashboard.py            → http://127.0.0.1:8766
"""

from __future__ import annotations

import argparse
import json
import math
import tempfile
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from toss_trader.config import AppConfig, Config, PathsConfig
from toss_trader.evidence import EvidenceInputs, decide, save_dossier
from toss_trader.execution import Executor, IntentState
from toss_trader.insights.events import EventCheck
from toss_trader.insights.reader import InsightRead, InsightStatus, write_insight
from toss_trader.ledger import Ledger
from toss_trader.market_data import Quote

KST = ZoneInfo("Asia/Seoul")
QL = [0.01] + [round(0.05 * i, 2) for i in range(1, 20)] + [0.99]


def _market(day: date, at: datetime) -> dict:
    def it(name, status, value, threshold, passed, detail=""):
        return {"name": name, "status": status, "value": value, "threshold": threshold, "passed": passed,
                "data_time": (day - timedelta(days=1)).isoformat(), "detail": detail}

    return {"date": day.isoformat(), "generated_at": at.isoformat(), "etf_ma20": "25640", "etf_ma60": "24980",
            "etf_last_close": "26050", "items": {
                "kospi_regime": it("kospi_regime", "active", "2712", "2655", True),
                "flow": it("flow", "active", 1_200_000_000_000, -2_800_000_000_000, True),
                "overseas": it("overseas", "active", "0.4", "-2.0", True, "SPY"),
                "fx": it("fx", "shadow", "0.6", "1.5", True),
                "volatility": it("volatility", "active", 0.142, 0.24, True)}}


def _forecast(day: date, at: datetime) -> dict:
    med, q10, q90 = 0.011, -0.024, 0.043
    qs = []
    for q in QL:
        v = (q10 - (0.1 - q) if q <= 0.1 else q10 + (med - q10) * (q - 0.1) / 0.4 if q <= 0.5
             else med + (q90 - med) * (q - 0.5) / 0.4 if q <= 0.9 else q90 + (q - 0.9))
        qs.append(math.log1p(v))
    return {"date": day.isoformat(), "generated_at": at.isoformat(), "status": "OK", "model_size": "123M",
            "quantile_levels": QL, "quantiles": qs}


def seed(base: Path, now: datetime, *, pending_approval: bool = True) -> Config:
    base.mkdir(parents=True, exist_ok=True)
    (base / "config").mkdir(exist_ok=True)
    (base / "config" / "events.toml").write_text(
        f'updated = {(now.date() - timedelta(days=5)).isoformat()}\n[[event]]\n'
        f'date = {(now.date() + timedelta(days=4)).isoformat()}\ntype = "FOMC_RESULT"\nblock_new_buy = true\n',
        encoding="utf-8")
    config = Config(app=AppConfig(mode="paper", paths=PathsConfig(base_dir=base)))
    ledger = Ledger.open(config.app.paths.db_path)
    ledger.ensure_initial(100_000)
    today = now.date()
    ins = config.app.paths.insights_dir
    write_insight(ins, "market", today, _market(today, now - timedelta(minutes=12)))
    write_insight(ins, "forecast", today, _forecast(today, now - timedelta(minutes=8)))
    write_insight(ins, "news", today, {
        "date": today.isoformat(), "generated_at": (now - timedelta(minutes=20)).isoformat(), "status": "OK",
        "market_risk": "MEDIUM", "summary": "미 금리 경계감, 반도체 실적 기대",
        "drivers": [{"claim": "금리", "direction": "negative", "severity": 2, "scope": "market",
                     "evidence_ids": ["n_0412", "n_0418"]}]})

    # 지난 거래일 자산 추이(예시) — 3주 보유 중
    days, d = [], today - timedelta(days=60)
    while d <= today:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    peak = 100_000
    for i, day in enumerate(days):
        eq = int(100_000 + 1_400 * math.sin(i / 6) + 40 * i - (900 if 24 <= i <= 28 else 0))
        if i == len(days) - 1:
            eq = 23_548 + 3 * 26_105  # 마지막 날: 전략 현금 + 3주 × 현재가
        peak = max(peak, eq)
        ledger.conn.execute("INSERT INTO daily_risk(date, realized_pnl, peak_equity, equity, halt_state) "
                            "VALUES (?,?,?,?,?)", (day.isoformat(), 0, peak, eq, "NONE"))
    ex = Executor(ledger, port=None, now=lambda: now - timedelta(days=2))  # type: ignore[arg-type]
    iid = ex.create_intent(symbol="496080", side="BUY", qty=3, limit_price=25_480, dossier_id=None)
    ledger.conn.execute("INSERT INTO broker_orders(order_id, intent_id, status) VALUES ('P000101', ?, 'FILLED')", (iid,))
    ex.set_state(iid, IntentState.FILLED, submitted_at=(now - timedelta(days=2)).isoformat())
    ledger.record_fill("P000101", "496080", "BUY", 3, 76_440, 12, 0, (now - timedelta(days=2, hours=-1)).isoformat())

    inp = EvidenceInputs(
        now=now.replace(hour=15, minute=0, second=0) if now.hour >= 15 else now - timedelta(days=1),
        symbol="496080", name="TIGER 코리아밸류업",
        quote=Quote("496080", 26_105, now, "ws", False), best_ask=26_105, best_bid=26_100,
        market=InsightRead(InsightStatus.OK, _market(today, now), Path("m")),
        news=InsightRead(InsightStatus.OK, {"status": "OK", "market_risk": "MEDIUM",
                                            "summary": "미 금리 경계감, 반도체 실적 기대",
                                            "drivers": [{"evidence_ids": ["n_0412", "n_0418"]}]}, Path("n")),
        forecast=InsightRead(InsightStatus.OK, _forecast(today, now), Path("f")),
        events=EventCheck(False, [], (today + timedelta(days=4), "FOMC_RESULT")),
        warnings=[], trading_suspended=False, liquidation_trading=False, position_qty=3,
        avg_cost=Decimal("25480"), buy_budget=3_000, commission_rate=Decimal("0.00015"))
    save_dossier(ledger, decide(inp, config.strategy), config.app.paths.reports_dir)

    if pending_approval:
        ex2 = Executor(ledger, port=None, now=lambda: now)  # type: ignore[arg-type]
        p = ex2.create_intent(symbol="496080", side="SELL", qty=3, limit_price=26_100, dossier_id=None)
        ex2.set_state(p, IntentState.AWAITING_USER)
    for code, level, msg, mins in (("DECISION", "INFO", "HOLD ['ALREADY_HELD']", 4), ("ORDER_FILL", "INFO",
                                   "BUY 496080 +3주 76,440원 (누적 3)", 2880), ("NEWS_UNAVAILABLE", "WARN",
                                   "LLM 응답 지연으로 1회 재시도 후 성공", 300), ("TRADER_START", "INFO", "트레이더 시작 (모드 paper)", 420)):
        ledger.conn.execute("INSERT INTO alerts(level, code, message, created_at) VALUES (?,?,?,?)",
                            (level, code, msg, (now - timedelta(minutes=mins)).isoformat()))
    for trig, mins in (("1520", 2900), ("startup", 420), ("1455", 5)):
        ledger.conn.execute("INSERT INTO reconciliation_runs(trigger, ok, diffs_json, created_at) VALUES (?,?,?,?)",
                            (trig, 1, "{}", (now - timedelta(minutes=mins)).isoformat()))
    ledger.set_state("heartbeat", (now - timedelta(seconds=3)).isoformat())
    ledger.set_state("last_quote", json.dumps({"symbol": "496080", "price": 26_100,
                                                "at": (now - timedelta(seconds=20)).isoformat(), "stale": False}))
    ledger.set_state("symbol_name", json.dumps({"496080": "TIGER 코리아밸류업"}, ensure_ascii=False))
    ledger.close()
    return config


def main() -> int:
    from toss_trader.dashboard.server import serve

    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8766)
    p.add_argument("--dir", default=None)
    p.add_argument("--no-browser", action="store_true")
    args = p.parse_args()
    base = Path(args.dir) if args.dir else Path(tempfile.mkdtemp(prefix="toss-dashboard-demo-"))
    config = seed(base, datetime.now(KST))
    print(f"예시 데이터: {base}")
    return serve(config, port=args.port, config_dir=base / "config", open_browser=not args.no_browser)


if __name__ == "__main__":
    raise SystemExit(main())
