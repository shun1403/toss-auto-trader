"""하루치 통합 리플레이 (Task 15-2). 실제 TraderApp + 페이퍼 브로커 + 가짜 시장 정보."""

import json
import sys
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_evidence import forecast_data, market_data, news_data  # noqa: E402

from toss_trader.config import AppConfig, Config, Mode, PathsConfig, Schedule, StrategyConfig  # noqa: E402
from toss_trader.execution import IntentState  # noqa: E402
from toss_trader.insights.reader import write_insight  # noqa: E402
from toss_trader.ledger import Ledger  # noqa: E402
from toss_trader.main import TraderApp  # noqa: E402
from toss_trader.market_data import Quote  # noqa: E402
from toss_trader.paper_broker import PaperBroker  # noqa: E402
from toss_trader.reconciliation import PaperAccount  # noqa: E402
from toss_trader.risk import SecurityState  # noqa: E402

KST = ZoneInfo("Asia/Seoul")
DAY1 = date(2026, 11, 3)


class Clock:
    def __init__(self):
        self.t = datetime(2026, 11, 3, 14, 50, tzinfo=KST)

    def __call__(self):
        return self.t

    def at(self, h, m, s=0, day=None):
        d = day or self.t.date()
        self.t = datetime(d.year, d.month, d.day, h, m, s, tzinfo=KST)


class FakeGateway:
    def __init__(self, clock):
        self.clock = clock
        self.price = 26_105
        self.ask, self.bid = 26_105, 26_100
        self.open_days = {DAY1: True, DAY1 + timedelta(days=1): True}
        self.warnings: list[str] = []
        self.errors, self.skew, self.forbidden = 0, 0.1, False

    async def quote(self, symbol):
        return Quote(symbol, self.price, self.clock() - timedelta(seconds=1), "ws", False)

    async def top_of_book(self, symbol):
        return self.ask, self.bid

    async def price_limits(self, symbol):
        return (int(self.price * 0.7) // 5 * 5, int(self.price * 1.3) // 5 * 5)

    async def security(self, symbol):
        return SecurityState("ETF", None, False, False, None), list(self.warnings), "TIGER 코리아밸류업"

    async def commission_rate(self):
        return Decimal("0.00015")

    async def market_open(self, day):
        return self.open_days.get(day, False)

    def health(self):
        return self.errors, self.skew, self.forbidden


def write_insights(insights, day, *, news=True, market=True, forecast=True, at=None):
    at = at or datetime(day.year, day.month, day.day, 14, 41, tzinfo=KST)
    if market:
        m = market_data()
        m.update(date=day.isoformat(), generated_at=at.isoformat())
        write_insight(insights, "market", day, m)
    if news:
        n = news_data()
        n.update(date=day.isoformat(), generated_at=at.isoformat())
        write_insight(insights, "news", day, n)
    if forecast:
        f = forecast_data()
        f.update(date=day.isoformat(), generated_at=at.isoformat())
        write_insight(insights, "forecast", day, f)


class World:
    def __init__(self, tmp_path, mode=Mode.PAPER, live_trading=False, decision_times=None, start=None, schedule=None):
        self.tmp = tmp_path
        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "events.toml").write_text("updated = 2026-10-25\n", encoding="utf-8")
        strategy = StrategyConfig(schedule=schedule or Schedule(decision_times=decision_times or [], decision_every_min=0))
        self.config = Config(app=AppConfig(mode=mode, live_trading=live_trading, paths=PathsConfig(base_dir=tmp_path)),
                             strategy=strategy)
        self.clock = Clock()
        if start:
            self.clock.at(*start)
        self.ledger = Ledger.open(self.config.app.paths.db_path)
        self.gw = FakeGateway(self.clock)
        self.paper = PaperBroker(now=self.clock)
        self.events = []
        self.paper.listeners.append(self.events.append)
        self.mode = mode
        self.app = TraderApp(self.config, self.ledger, self.gw, self.paper, PaperAccount(self.paper),
                             mode=lambda: self.mode, now=self.clock, config_dir=cfg_dir,
                             port_kind="paper" if mode in (Mode.PAPER, Mode.OBSERVE) else "live")
        self.insights = self.config.app.paths.insights_dir

    async def drain(self):
        while self.events:
            await self.app.executor.on_order_update(self.events.pop(0))

    async def tick_at(self, h, m, s=0, day=None):
        self.clock.at(h, m, s, day)
        await self.app.tick()
        await self.drain()

    def intents(self):
        return self.app.executor.intents_in(set(IntentState))

    def alerts(self, code):
        return self.ledger.conn.execute("SELECT COUNT(*) FROM alerts WHERE code=?", (code,)).fetchone()[0]


async def test_full_day_paper_replay_and_next_day_stop_loss(tmp_path):
    w = World(tmp_path)
    write_insights(w.insights, DAY1)
    await w.app.startup()
    await w.tick_at(14, 55)
    assert w.ledger.conn.execute("SELECT trigger, ok FROM reconciliation_runs ORDER BY id DESC").fetchone() == ("1455", 1)
    await w.tick_at(15, 0, 1)
    dossier = w.ledger.conn.execute("SELECT decision FROM evidence_dossiers").fetchone()
    assert dossier == ("BUY",)
    [intent] = w.intents()
    assert intent["state"] == IntentState.ACCEPTED and intent["qty"] == 3
    assert (tmp_path / "reports" / "evidence" / "20261103.md").exists()

    w.paper.on_trade("496080", 26_100, 1)
    w.paper.on_trade("496080", 26_095, 5)
    await w.drain()
    assert w.app.executor.intent(intent["intent_id"])["state"] == IntentState.FILLED
    await w.tick_at(15, 15)
    await w.tick_at(15, 20)
    assert w.ledger.conn.execute("SELECT ok FROM reconciliation_runs ORDER BY id DESC").fetchone() == (1,)
    assert w.ledger.strategy_cash() == w.paper.cash
    assert w.ledger.get_state("heartbeat")

    # 다음 날 장중 급락 → 손절선(평균가 × 0.97) 터치 → 즉시 매도
    day2 = DAY1 + timedelta(days=1)
    w.clock.at(10, 0, day=day2)
    avg = w.ledger.position("496080").cost_basis_krw / 3
    stop_px = int(avg * 0.97) // 5 * 5
    w.gw.price, w.gw.ask, w.gw.bid = stop_px + 10, stop_px + 15, stop_px + 10
    await w.app.on_trade("496080", stop_px + 10, w.clock())
    assert len(w.intents()) == 1  # 아직 손절선 위
    w.gw.price, w.gw.ask, w.gw.bid = stop_px, stop_px + 5, stop_px
    await w.app.on_trade("496080", stop_px, w.clock())
    sell = [i for i in w.intents() if i["side"] == "SELL"]
    assert len(sell) == 1 and sell[0]["state"] == IntentState.ACCEPTED
    w.paper.on_trade("496080", stop_px + 5, 3)
    await w.drain()
    assert w.ledger.position("496080").qty == 0 and w.paper.holdings["496080"] == 0
    assert w.ledger.strategy_cash() == w.paper.cash
    w.ledger.check_invariant()
    assert w.alerts("STOP_LOSS_TRIGGERED") == 1


async def test_holiday_makes_no_decision(tmp_path):
    w = World(tmp_path)
    w.gw.open_days[DAY1] = False
    write_insights(w.insights, DAY1)
    await w.app.startup()
    await w.tick_at(15, 0, 1)
    assert w.ledger.conn.execute("SELECT COUNT(*) FROM evidence_dossiers").fetchone()[0] == 0


async def test_missing_news_job_holds(tmp_path):
    w = World(tmp_path)
    write_insights(w.insights, DAY1, news=False)
    await w.app.startup()
    await w.tick_at(15, 0, 1)
    row = w.ledger.conn.execute("SELECT decision, reason_codes FROM evidence_dossiers").fetchone()
    assert row[0] == "HOLD" and "V1_NO_DATA" in json.loads(row[1])
    assert w.intents() == []


async def test_delayed_market_job_holds(tmp_path):
    w = World(tmp_path)
    write_insights(w.insights, DAY1, at=datetime(2026, 11, 3, 13, 0, tzinfo=KST))  # 2시간 전 결과
    await w.app.startup()
    await w.tick_at(15, 0, 1)
    row = w.ledger.conn.execute("SELECT decision, reason_codes FROM evidence_dossiers").fetchone()
    assert row[0] == "HOLD" and "L2_NO_DATA" in json.loads(row[1])


async def test_restart_after_decision_does_not_repeat(tmp_path):
    w = World(tmp_path)
    write_insights(w.insights, DAY1)
    await w.app.startup()
    await w.tick_at(15, 0, 1)
    w2 = TraderApp(w.config, w.ledger, w.gw, w.paper, PaperAccount(w.paper), mode=lambda: Mode.PAPER, now=w.clock,
                   config_dir=tmp_path / "config")
    w.clock.at(15, 3)
    await w2.startup()
    await w2.tick()
    assert w.ledger.conn.execute("SELECT COUNT(*) FROM evidence_dossiers").fetchone()[0] == 1
    assert len(w.paper.orders) == 1


async def test_observe_mode_records_dossier_but_never_orders(tmp_path):
    w = World(tmp_path, mode=Mode.OBSERVE)
    write_insights(w.insights, DAY1)
    await w.app.startup()
    await w.tick_at(15, 0, 1)
    assert w.ledger.conn.execute("SELECT decision FROM evidence_dossiers").fetchone() == ("BUY",)
    assert w.intents() == [] and not w.paper.orders


async def test_approve_mode_without_live_flag_never_sends(tmp_path):
    w = World(tmp_path, mode=Mode.APPROVE, live_trading=False)
    write_insights(w.insights, DAY1)
    await w.app.startup()
    await w.tick_at(15, 0, 1)
    [intent] = w.intents()
    assert intent["state"] == IntentState.REJECTED
    assert "LIVE_TRADING_DISABLED" in intent["risk_result_json"]
    assert not w.paper.orders


async def test_approve_mode_flow_with_grant_and_expiry(tmp_path):
    w = World(tmp_path, mode=Mode.APPROVE, live_trading=True)
    write_insights(w.insights, DAY1)
    await w.app.startup()
    await w.tick_at(15, 0, 1)
    [intent] = w.intents()
    assert intent["state"] == IntentState.AWAITING_USER
    w.clock.at(15, 4)
    w.app.approvals.grant(intent["intent_id"][:8], by="cli")
    await w.tick_at(15, 4, 2)  # 트레이더가 재검증 후 제출 (테스트에선 페이퍼 포트)
    assert w.app.executor.intent(intent["intent_id"])["state"] == IntentState.ACCEPTED

    w2 = World(tmp_path / "b", mode=Mode.APPROVE, live_trading=True)
    write_insights(w2.insights, DAY1)
    await w2.app.startup()
    await w2.tick_at(15, 0, 1)
    await w2.tick_at(15, 10, 1)
    [i2] = w2.intents()
    assert i2["state"] == IntentState.EXPIRED and w2.alerts("APPROVAL_EXPIRED") == 1


async def test_kill_switch_blocks_decision_order(tmp_path):
    w = World(tmp_path)
    write_insights(w.insights, DAY1)
    await w.app.startup()
    w.app.kill.activate("test")
    await w.tick_at(15, 0, 1)
    [intent] = w.intents()
    assert intent["state"] == IntentState.REJECTED and "KILL_SWITCH" in intent["risk_result_json"]


async def test_cli_stop_request_cancels_open_orders(tmp_path):
    w = World(tmp_path)
    write_insights(w.insights, DAY1)
    await w.app.startup()
    await w.tick_at(15, 0, 1)
    w.ledger.set_state("cancel_all_requested", "now")
    await w.tick_at(15, 1)
    assert w.intents()[0]["state"] == IntentState.CANCELED
    assert w.ledger.get_state("cancel_all_requested") is None


async def test_end_of_day_cancels_unfilled_buy(tmp_path):
    w = World(tmp_path)
    write_insights(w.insights, DAY1)
    await w.app.startup()
    await w.tick_at(15, 0, 1)
    await w.tick_at(15, 15)
    assert w.intents()[0]["state"] == IntentState.CANCELED


async def test_api_errors_and_clock_skew_trigger_halt_buy(tmp_path):
    w = World(tmp_path)
    await w.app.startup()
    w.gw.errors = 3
    await w.tick_at(14, 0)
    assert w.app.kill.halt_state(DAY1).value == "HALT_BUY"


async def test_paper_and_live_mode_port_mismatch_refuses(tmp_path):
    w = World(tmp_path)
    write_insights(w.insights, DAY1)
    await w.app.startup()
    w.mode = Mode.APPROVE  # CLI로 바꿨지만 페이퍼 포트로 시작됨 → 재시작 전까지 주문 안 함
    await w.tick_at(15, 0, 1)
    assert w.intents() == [] and w.alerts("MODE_PORT_MISMATCH") == 1


async def test_daily_report_and_backup_after_replay(tmp_path):
    from scripts.backup import backup
    from scripts.daily_report import build_report

    w = World(tmp_path)
    write_insights(w.insights, DAY1)
    await w.app.startup()
    await w.tick_at(15, 0, 1)
    w.paper.on_trade("496080", 26_000, 3)
    await w.drain()
    await w.tick_at(15, 20)
    text = build_report(w.ledger, w.config, DAY1, tmp_path / "config")
    for section in ("## 상태", "## 근거 카드", "## 뉴스 위험도", "## Timestral 예측", "## 주문·체결", "## 손익",
                    "## 대사", "## 경고·오류", "## 다음 거래일 이벤트"):
        assert section in text
    assert "**BUY**" in text and "체결" in text and "FILLED" in text
    path = backup(w.config.app.paths.db_path, tmp_path / "bk", datetime(2026, 11, 3, 16, 0))
    import sqlite3

    assert sqlite3.connect(path).execute("SELECT COUNT(*) FROM fills").fetchone()[0] >= 1
    for i in range(16):
        backup(w.config.app.paths.db_path, tmp_path / "bk", datetime(2026, 11, 4, 16, 0) + timedelta(days=i))
    assert len(list((tmp_path / "bk").glob("*.sqlite3"))) == 14


def test_recent_q90_reads_0_9_quantile(tmp_path):
    import math

    w = World(tmp_path)
    levels = [0.01] + [round(0.05 * i, 2) for i in range(1, 20)] + [0.99]
    for v in (0.02, -0.01):
        qs = [v if lv == 0.9 else lv for lv in levels]
        w.ledger.conn.execute("INSERT INTO forecasts(run_at, status, quantiles_json) VALUES (?,?,?)",
                              ("2026-11-03T14:40:00+09:00", "OK", json.dumps(qs)))
    assert w.app._recent_q90() == pytest.approx([math.expm1(0.02), math.expm1(-0.01)])


async def test_paper_restart_restores_balance_and_reconciles(tmp_path):
    from toss_trader.main import restore_paper_state

    w = World(tmp_path)
    write_insights(w.insights, DAY1)
    await w.app.startup()
    await w.tick_at(15, 0, 1)
    w.paper.on_trade("496080", 26_000, 2)  # 3주 중 2주만 체결된 상태에서
    await w.drain()
    assert w.ledger.position("496080").qty == 2
    old_ids = set(w.paper.orders)

    # 서비스 재시작 → 페이퍼 브로커는 빈 상태로 새로 만들어진다
    paper2 = PaperBroker(now=w.clock)
    w2 = TraderApp(w.config, w.ledger, w.gw, paper2, PaperAccount(paper2), mode=lambda: Mode.PAPER, now=w.clock,
                   config_dir=tmp_path / "config")
    assert restore_paper_state(paper2, w2.executor) == 1
    assert paper2.cash == w.ledger.strategy_cash() and paper2.holdings == {"496080": 2}
    await w2.startup()
    run = w.ledger.conn.execute("SELECT ok, diffs_json FROM reconciliation_runs ORDER BY id DESC").fetchone()
    assert run[0] == 1, run
    assert w2.kill.halt_state(DAY1).value == "NONE"
    # 새 실행의 주문번호는 이전 실행과 겹치지 않는다
    iid = w2.executor.create_intent(symbol="496080", side="SELL", qty=1, limit_price=26_100, dossier_id=None)
    from toss_trader.risk import evaluate
    from test_risk import RISK, holding_ctx, sell_req
    order = evaluate(sell_req(qty=1, limit_price=26_100, intent_id=iid),
                     holding_ctx(now=w.clock(), price_at=w.clock(), price=26_100, position_qty=2, sellable_qty=2), RISK).order
    await w2.executor.submit(order)
    assert not (set(paper2.orders) & old_ids)


# ---------------------------------------------------------------- 하루 여러 번 판단


async def test_unfilled_buy_is_retried_at_next_cycle(tmp_path):
    w = World(tmp_path, decision_times=[time(10, 0), time(11, 0)], start=(9, 0))
    await w.app.startup()
    write_insights(w.insights, DAY1, at=datetime(2026, 11, 3, 9, 50, tzinfo=KST))
    await w.tick_at(10, 0, 1)
    [first] = w.intents()
    assert first["state"] == IntentState.ACCEPTED  # 체결 안 됨(가격이 안 옴)

    await w.tick_at(10, 53)  # 다음 판단 7분 전: 미체결 매수 취소
    assert w.app.executor.intent(first["intent_id"])["state"] == IntentState.CANCELED
    assert w.alerts("CYCLE_CANCEL") == 1
    write_insights(w.insights, DAY1, at=datetime(2026, 11, 3, 10, 50, tzinfo=KST))
    await w.tick_at(10, 55)
    assert w.ledger.conn.execute("SELECT trigger, ok FROM reconciliation_runs ORDER BY id DESC").fetchone() == ("1055", 1)
    w.gw.price, w.gw.ask, w.gw.bid = 26_000, 26_000, 25_995
    await w.tick_at(11, 0, 1)
    second = [i for i in w.intents() if i["intent_id"] != first["intent_id"]]
    assert len(second) == 1 and second[0]["state"] == IntentState.ACCEPTED and second[0]["limit_price"] == 26_000
    assert w.ledger.conn.execute("SELECT COUNT(*) FROM evidence_dossiers").fetchone()[0] == 2
    w.paper.on_trade("496080", 25_995, 5)  # 지정가보다 낮은 체결이 와야 페이퍼 체결
    await w.drain()
    assert w.ledger.position("496080").qty == 3
    w.ledger.check_invariant()


async def test_missed_approval_gets_new_request_next_cycle(tmp_path):
    w = World(tmp_path, mode=Mode.APPROVE, live_trading=True, decision_times=[time(10, 0), time(11, 0)], start=(9, 0))
    await w.app.startup()
    write_insights(w.insights, DAY1, at=datetime(2026, 11, 3, 9, 50, tzinfo=KST))
    await w.tick_at(10, 0, 1)
    [first] = w.intents()
    assert first["state"] == IntentState.AWAITING_USER
    await w.tick_at(10, 11)  # 승인 대기 10분 경과 → 자동 마감
    assert w.app.executor.intent(first["intent_id"])["state"] == IntentState.EXPIRED
    write_insights(w.insights, DAY1, at=datetime(2026, 11, 3, 10, 50, tzinfo=KST))
    await w.tick_at(11, 0, 1)
    pending = w.app.approvals.pending()
    assert len(pending) == 1 and pending[0]["intent_id"] != first["intent_id"]
    w.clock.at(11, 5)
    assert await w.app.approvals.approve(pending[0]["intent_id"][:8]) == IntentState.ACCEPTED


async def test_restart_mid_day_skips_past_cycles_only(tmp_path):
    w = World(tmp_path, decision_times=[time(10, 0), time(13, 0)], start=(11, 30))
    await w.app.startup()
    write_insights(w.insights, DAY1, at=datetime(2026, 11, 3, 11, 25, tzinfo=KST))
    await w.tick_at(11, 31)
    assert w.ledger.conn.execute("SELECT COUNT(*) FROM evidence_dossiers").fetchone()[0] == 0
    write_insights(w.insights, DAY1, at=datetime(2026, 11, 3, 12, 50, tzinfo=KST))
    await w.tick_at(13, 0, 1)
    assert w.ledger.conn.execute("SELECT COUNT(*) FROM evidence_dossiers").fetchone()[0] == 1


async def test_default_schedule_decides_every_15_minutes_from_open(tmp_path):
    w = World(tmp_path, schedule=Schedule(), start=(9, 0))
    names = {j.name: j.at for j in w.app.jobs}
    assert names["prepare_0915"] == time(9, 8) and names["reconcile_0915"] == time(9, 10)
    assert names["decision_1500"] == time(15, 0) and "decision_1445" in names
    await w.app.startup()
    write_insights(w.insights, DAY1, at=datetime(2026, 11, 3, 9, 0, tzinfo=KST))
    await w.tick_at(9, 15, 1)
    [intent] = w.intents()
    assert intent["state"] == IntentState.ACCEPTED
    write_insights(w.insights, DAY1, at=datetime(2026, 11, 3, 9, 25, tzinfo=KST))
    await w.tick_at(9, 23)  # 다음 판단(09:30) 7분 전 → 미체결 매수 취소
    await w.tick_at(9, 30, 1)
    assert len(w.intents()) == 2


async def test_decide_now_from_dashboard(tmp_path):
    w = World(tmp_path, start=(10, 2))
    await w.app.startup()
    write_insights(w.insights, DAY1, at=datetime(2026, 11, 3, 10, 0, tzinfo=KST))
    w.ledger.set_state("decide_now_requested", w.clock().isoformat())
    await w.tick_at(10, 2, 1)
    assert w.ledger.conn.execute("SELECT COUNT(*) FROM evidence_dossiers").fetchone()[0] == 1
    assert w.ledger.get_state("decide_now_requested") is None
    [intent] = w.intents()
    # 미체결이 있으면 다시 눌러도 바로 판단하지 않는다
    w.ledger.set_state("decide_now_requested", w.clock().isoformat())
    await w.tick_at(10, 3)
    assert w.ledger.conn.execute("SELECT COUNT(*) FROM evidence_dossiers").fetchone()[0] == 1
    assert w.alerts("DECIDE_NOW_SKIPPED") == 1
    # 장 밖·오래된 요청은 무시
    w.ledger.set_state("decide_now_requested", w.clock().isoformat())
    await w.tick_at(16, 0)
    assert w.alerts("DECIDE_NOW_SKIPPED") == 1  # 2분 넘게 지난 요청이라 조용히 버림
    w.ledger.set_state("decide_now_requested", w.clock().isoformat())
    await w.tick_at(16, 0, 5)
    assert w.alerts("DECIDE_NOW_SKIPPED") == 2


def _with_examples(w):
    import shutil

    root = Path(__file__).resolve().parents[1] / "config"
    for f in ("risk", "strategy", "app", "news"):
        shutil.copy(root / f"{f}.example.toml", w.tmp / "config" / f"{f}.example.toml")


async def test_profile_request_applies_and_restarts(tmp_path):
    from toss_trader.config import load_config

    w = World(tmp_path, start=(10, 0))
    _with_examples(w)
    await w.app.startup()
    w.ledger.set_state("profile_requested", json.dumps({"profile": "hold", "at": w.clock().isoformat()}))
    await w.tick_at(10, 0, 1)
    assert w.app.restart_requested and w.alerts("PROFILE_CHANGED") == 1
    c = load_config(tmp_path / "config")
    assert c.strategy.entry.rule == "hold" and c.strategy.version == "1.2.1h"


async def test_profile_request_refused_in_live_mode(tmp_path):
    w = World(tmp_path, mode=Mode.APPROVE, live_trading=True, start=(10, 0))
    _with_examples(w)
    await w.app.startup()
    w.ledger.set_state("profile_requested", json.dumps({"profile": "hold", "at": w.clock().isoformat()}))
    await w.tick_at(10, 0, 1)
    assert not w.app.restart_requested and w.alerts("PROFILE_SKIPPED") == 1
    assert not (tmp_path / "config" / "strategy.toml").exists()


async def test_trader_records_last_quote_for_dashboard(tmp_path):
    w = World(tmp_path, start=(10, 0))
    await w.app.startup()
    await w.tick_at(10, 0, 1)
    q = json.loads(w.ledger.get_state("last_quote"))
    assert q["symbol"] == "496080" and q["price"] == 26_105 and not q["stale"]


async def test_sell_now_sells_all_and_can_pause_buys(tmp_path):
    w = World(tmp_path)
    write_insights(w.insights, DAY1)
    await w.app.startup()
    await w.tick_at(15, 0, 1)
    w.paper.on_trade("496080", 26_100, 3)
    await w.drain()
    assert w.ledger.position("496080").qty == 3
    w.ledger.set_state("sell_now_requested", json.dumps({"at": w.clock().isoformat(), "pause": True}))
    await w.tick_at(15, 0, 3)
    sell = [i for i in w.intents() if i["side"] == "SELL"]
    assert len(sell) == 1 and sell[0]["qty"] == 3 and sell[0]["limit_price"] == 26_100
    assert w.ledger.get_state("buy_paused") == "1" and w.alerts("BUY_PAUSED") == 1
    w.paper.on_trade("496080", 26_105, 3)
    await w.drain()
    assert w.ledger.position("496080").qty == 0
    # 다음 날 판단이 매수여도 일시정지 중이면 사지 않는다
    day2 = DAY1 + timedelta(days=1)
    write_insights(w.insights, day2)
    await w.tick_at(15, 0, 1, day=day2)
    assert [i for i in w.intents() if i["side"] == "BUY" and i["created_at"].startswith(day2.isoformat())] == []
    w.ledger.set_state("buy_paused", None)
    w.app._done.discard((day2, "decision_1500"))
    await w.tick_at(15, 0, 5, day=day2)
    assert [i for i in w.intents() if i["side"] == "BUY" and i["created_at"].startswith(day2.isoformat())]


async def test_sell_now_skips_without_position(tmp_path):
    w = World(tmp_path, start=(10, 0))
    await w.app.startup()
    w.ledger.set_state("sell_now_requested", json.dumps({"at": w.clock().isoformat(), "pause": False}))
    await w.tick_at(10, 0, 1)
    assert w.intents() == [] and w.alerts("SELL_NOW_SKIPPED") == 1
