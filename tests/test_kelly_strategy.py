"""하프 켈리 성향: 근거 판단(evidence), 성향 선택(페이퍼 전용), 트레이더에서 위험 게이트를 거치는지."""

import json
import shutil
import sys
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_evidence import NOW, forecast_data, inputs, market_data, news_data, ok  # noqa: E402
from test_replay import DAY1, KST, World, write_insights  # noqa: E402

import toss_trader.main as trader_main  # noqa: E402
from toss_trader.config import (  # noqa: E402
    KellyRule,
    Mode,
    RebalanceRule,
    RiskConfig,
    Sizing,
    StrategyConfig,
    load_config,
    paper_only_block_reason,
)
from toss_trader.evidence import Decision, decide, render_markdown  # noqa: E402
from toss_trader.execution import IntentState  # noqa: E402
from toss_trader.insights.events import EventCheck  # noqa: E402
from toss_trader.insights.reader import write_insight  # noqa: E402
from toss_trader.market_data import Quote  # noqa: E402
from toss_trader.profiles import PROFILES, ProfileNotAllowed, apply_profile, configs_for, current_profile  # noqa: E402
from toss_trader.sizing import TRADING_DAYS, ReturnStats  # noqa: E402
from toss_trader.strategy import Signal, make_signal  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
KCFG = StrategyConfig(version="1.3.0k", sizing=Sizing(mode="half_kelly"))


def stats_for(weight, vol=None):
    """기본 설정(배수 0.5, 축소 0.5, 무위험 2.5%)에서 목표 비중이 `weight`가 되는 수익률 통계.

    변동성을 안 주면 20%, 목표가 커서 기대 초과수익 상한(연 6%)에 걸리면 15%를 쓴다.
    """
    vol = vol or (0.20 if weight <= 0.7 else 0.15)
    var = vol * vol / TRADING_DAYS
    sample = (weight / 0.5) * var / 0.5  # 사용 초과수익 = 축소 0.5 × 표본
    assert sample * 0.5 * TRADING_DAYS <= 0.06, "상한(연 6%)에 걸리지 않는 조합만"
    return ReturnStats(True, "", 250, 60, sample - var / 2 + 0.025 / TRADING_DAYS, var, "2026-11-02")


NEGATIVE = ReturnStats(True, "", 250, 60, -0.0005, 0.0002, "2026-11-02")  # 최근 1년 수익이 나쁨 → 목표 0


def kelly_market(stats, **over):
    m = market_data(**over)
    if stats is not None:
        m["extra"] = {"kelly": stats.to_json()}
    return m


def kinputs(weight=0.55, *, stats=None, **over):
    base = dict(market=ok(kelly_market(stats or stats_for(weight)), "market"), equity=100_000)
    base.update(over)
    return inputs(**base)


# ---------------------------------------------------------------- 근거 판단 (evidence.decide)


def test_entry_size_follows_kelly_target_and_card_records_inputs():
    d = decide(kinputs(0.55), KCFG)  # 한 주 26.1% → 55%면 2주 (all_in이면 3주)
    assert (d.decision, d.qty, d.limit_price, d.reason_codes) == (Decision.BUY, 2, 26_105, ["KELLY_ENTRY"])
    k1, k2 = d.layers["K1"], d.layers["K2"]
    assert k1.passed is True and "목표 55.0% = 0.5 × f* 1.10" in k1.value
    assert "연 변동성 20.0%" in k1.value and "표본 평균 250일·분산 60일" in k1.value and k1.data_time == "2026-11-02"
    assert "현재 0.0%(0주) → 목표 55.0%" in k2.value and "한 주 26.1%" in k2.value and "매수 2주" in k2.value
    text = render_markdown(d)
    assert "K1 켈리 비중" in text and "K2 리밸런싱" in text and "BUY 2주 @ 26,105" in text
    assert set(json.loads(d.to_json())["layers"]) >= {"L1", "V3", "K1", "K2"}
    assert make_signal(d, 7).qty == 2


def test_all_in_config_ignores_kelly_stats():
    d = decide(kinputs(0.30), StrategyConfig())
    assert (d.decision, d.qty, d.reason_codes) == (Decision.BUY, 3, [])
    assert "K1" not in d.layers and "K2" not in d.layers


def test_veto_and_trend_still_decide_whether_to_buy():
    blocked = EventCheck(True, ["FOMC 결과 발표일"], updated=date(2026, 10, 25))
    assert decide(kinputs(0.55, events=blocked), KCFG).reason_codes == ["V2_EVENT_DAY"]
    high = decide(kinputs(0.55, news=ok(news_data("HIGH"), "news")), KCFG)
    assert high.decision is Decision.HOLD and high.reason_codes == ["V1_NEWS_HIGH"]
    weak = decide(kinputs(0.55, quote=Quote("496080", 25_500, NOW - timedelta(seconds=2), "ws", False)), KCFG)
    assert weak.decision is Decision.HOLD and "L1_FAIL" in weak.reason_codes
    assert decide(kinputs(0.55, warnings=["투자경고"]), KCFG).reason_codes == ["V3_STOCK_STATE"]


def test_veto_day_does_not_increase_but_can_decrease():
    blocked = EventCheck(True, ["FOMC 결과 발표일"], updated=date(2026, 10, 25))
    held = dict(position_qty=1, avg_cost=Decimal(26_000), events=blocked)
    up = decide(kinputs(0.80, **held), KCFG)  # 목표 80%지만 거부권이 걸린 날
    assert up.decision is Decision.HOLD and up.reason_codes == ["ALREADY_HELD", "V2_EVENT_DAY"]
    assert "늘리지 않음" in up.layers["K2"].value
    down = decide(kinputs(0.30, position_qty=3, avg_cost=Decimal(26_000), events=blocked), KCFG)
    assert (down.decision, down.qty, down.limit_price, down.reason_codes) == (Decision.SELL, 1, 26_100, ["REBALANCE_DOWN"])


def test_rebalance_up_when_allowed_and_hold_inside_band():
    held = dict(position_qty=1, avg_cost=Decimal(26_000))
    up = decide(kinputs(0.80, **held), KCFG)
    assert (up.decision, up.qty, up.reason_codes) == (Decision.BUY, 2, ["REBALANCE_UP"])
    still = decide(kinputs(0.45, **held), KCFG)  # 차이 19% < 한 주 26%
    assert still.decision is Decision.HOLD and still.reason_codes == ["ALREADY_HELD", "REBALANCE_SUB_SHARE"]
    assert "한 주 미만 차이" in still.layers["K2"].value


def test_min_interval_and_budget_limit_increase():
    held = dict(position_qty=1, avg_cost=Decimal(26_000))
    recent = decide(kinputs(0.80, last_trade_date=NOW.date() - timedelta(days=2), **held), KCFG)
    assert recent.reason_codes == ["ALREADY_HELD", "REBALANCE_MIN_INTERVAL"]
    tight = decide(kinputs(0.80, buy_budget=30_000), KCFG)  # 목표는 3주지만 예산은 1주
    assert (tight.decision, tight.qty) == (Decision.BUY, 1) and "줄임" in tight.layers["K2"].value
    assert decide(kinputs(0.80, buy_budget=10_000), KCFG).reason_codes == ["QTY_ZERO"]
    assert decide(kinputs(0.80, buy_budget=None), KCFG).reason_codes == ["BUDGET_UNKNOWN"]
    assert decide(kinputs(0.80, best_ask=None), KCFG).reason_codes == ["ORDERBOOK_MISSING"]


def test_existing_exit_rules_sell_everything_first():
    low = Quote("496080", 25_500, NOW - timedelta(seconds=2), "ws", False)  # MA20(25,640) 아래
    d = decide(kinputs(0.80, position_qty=2, avg_cost=Decimal(25_600), quote=low, best_bid=25_495), KCFG)
    assert (d.decision, d.qty, d.reason_codes) == (Decision.SELL, 2, ["EXIT_TREND"])
    stop = Quote("496080", 25_900, NOW - timedelta(seconds=2), "ws", False)
    d = decide(kinputs(0.80, position_qty=2, avg_cost=Decimal(26_800), quote=stop, best_bid=25_895), KCFG)
    assert d.decision is Decision.SELL and d.qty == 2 and "STOP_LOSS" in d.reason_codes


def test_unknown_estimate_neither_buys_nor_sells():
    for market in (kelly_market(None), kelly_market(ReturnStats(False, "INSUFFICIENT_SAMPLES", 40, 40)),
                   {**kelly_market(None), "extra": {"kelly": {"ok": True, "mean": "x"}}}):
        flat = decide(kinputs(market=ok(market, "market")), KCFG)
        assert flat.decision is Decision.HOLD and flat.reason_codes == ["KELLY_NO_DATA"]
        assert flat.layers["K1"].passed is None and "목표 비중 0" in flat.layers["K1"].detail
        held = decide(kinputs(market=ok(market, "market"), position_qty=2, avg_cost=Decimal(26_000)), KCFG)
        assert held.decision is Decision.HOLD and held.reason_codes == ["ALREADY_HELD", "KELLY_NO_DATA"]
    assert decide(kinputs(0.55, equity=None), KCFG).reason_codes == ["EQUITY_UNKNOWN"]


def test_zero_target_stays_out_or_exits():
    flat = decide(kinputs(stats=NEGATIVE), KCFG)
    assert flat.decision is Decision.HOLD and flat.reason_codes == ["KELLY_ZERO"] and flat.layers["K1"].passed is False
    held = decide(kinputs(stats=NEGATIVE, position_qty=2, avg_cost=Decimal(26_000)), KCFG)
    assert (held.decision, held.qty, held.limit_price, held.reason_codes) == (Decision.SELL, 2, 26_100, ["KELLY_EXIT"])
    no_bid = decide(kinputs(stats=NEGATIVE, position_qty=2, avg_cost=Decimal(26_000), best_bid=None), KCFG)
    assert no_bid.decision is Decision.HOLD and "ORDERBOOK_MISSING" in no_bid.reason_codes


def test_forecast_option_only_lowers_target():
    cfg = KCFG.model_copy(update={"kelly": KellyRule(use_forecast=True)})
    base = decide(kinputs(0.80), cfg)  # 예측 중앙값 +1.1%/5일 → 과거 수익률보다 낙관적 → 그대로
    assert base.qty == 3 and "예측" in base.layers["K1"].value
    weak = decide(kinputs(0.80, forecast=ok(forecast_data(median=0.00054), "forecast")), cfg)  # 5일 +0.054%
    assert weak.qty == 1 and "Timestral 중앙값" in weak.layers["K1"].value
    missing = decide(kinputs(0.80, forecast=ok({"status": "FAILED"}, "forecast")), cfg)
    assert missing.qty == 3 and "예측 없음" in missing.layers["K1"].value
    assert decide(kinputs(0.80, forecast=ok(forecast_data(median=0.00054), "forecast")), KCFG).qty == 3  # 옵션이 꺼져 있으면 무시


def test_paper_only_block_stops_buys_but_not_sells():
    d = decide(kinputs(0.55, paper_only_blocked=True), KCFG)
    assert d.decision is Decision.HOLD and d.reason_codes == ["PAPER_ONLY_STRATEGY"]
    sell = decide(kinputs(stats=NEGATIVE, position_qty=1, avg_cost=Decimal(26_000), paper_only_blocked=True), KCFG)
    assert sell.decision is Decision.SELL
    assert paper_only_block_reason(KCFG, Mode.PAPER) is None and paper_only_block_reason(KCFG, Mode.OBSERVE) is None
    assert "페이퍼 전용" in paper_only_block_reason(KCFG, Mode.APPROVE)
    assert "페이퍼 전용" in paper_only_block_reason(KCFG, Mode.AUTO)
    assert paper_only_block_reason(StrategyConfig(), Mode.AUTO) is None


# ---------------------------------------------------------------- 성향 선택: 페이퍼 전용


@pytest.fixture
def cfg_dir(tmp_path):
    d = tmp_path / "config"
    d.mkdir()
    for f in ("risk", "strategy", "app", "news"):
        shutil.copy(ROOT / "config" / f"{f}.example.toml", d / f"{f}.example.toml")
        shutil.copy(ROOT / "config" / f"{f}.example.toml", d / f"{f}.toml")
    return d


def set_app(cfg_dir, mode, base=None):
    text = f'mode = "{mode}"\nlive_trading = {"true" if mode in ("approve", "auto") else "false"}\n'
    if base:
        text += f"[paths]\nbase_dir = '{Path(base).as_posix()}'\n"
    (cfg_dir / "app.toml").write_text(text, encoding="utf-8")


def test_kelly_profile_is_listed_and_paper_only():
    assert list(PROFILES) == ["stable", "aggressive", "hold", "kelly"]
    assert [p.key for p in PROFILES.values() if p.paper_only] == ["kelly"]
    cfg, risk = configs_for(PROFILES["kelly"])
    assert cfg.paper_only and (cfg.sizing.mode, cfg.entry.rule, cfg.entry.market_filter) == ("half_kelly", "trend", True)
    assert cfg.kelly.multiplier == Decimal("0.5") and cfg.veto.news_veto
    assert risk == RiskConfig()  # 손실 한도는 가장 엄격한 기본값 그대로


@pytest.mark.parametrize("mode", ["paper", "observe"])
def test_kelly_profile_selectable_in_paper_and_back(cfg_dir, mode):
    set_app(cfg_dir, mode)
    lines = apply_profile(cfg_dir, "kelly")
    assert "하프 켈리형" in lines[0]
    c = load_config(cfg_dir)
    assert (c.strategy.version, c.strategy.sizing.mode, c.strategy.paper_only) == ("1.3.0k", "half_kelly", True)
    assert c.risk.max_drawdown_pct is None and c.risk.drawdown_limit_krw(100_000) == 5_000
    assert current_profile(cfg_dir) == "kelly"
    apply_profile(cfg_dir, "stable")  # 돌아가면 비중 방식도 되돌아간다
    c = load_config(cfg_dir)
    assert (c.strategy.version, c.strategy.sizing.mode, c.strategy.paper_only) == ("1.0.0", "all_in", False)


@pytest.mark.parametrize("mode", ["approve", "auto"])
def test_kelly_profile_refused_in_live_mode(cfg_dir, mode):
    set_app(cfg_dir, mode)
    before = (cfg_dir / "strategy.toml").read_text(encoding="utf-8")
    with pytest.raises(ProfileNotAllowed, match="페이퍼 전용"):
        apply_profile(cfg_dir, "kelly")
    assert (cfg_dir / "strategy.toml").read_text(encoding="utf-8") == before
    assert current_profile(cfg_dir) == "stable"
    assert "공격형" in apply_profile(cfg_dir, "aggressive")[0]  # 기존 성향은 전과 같이 바꿀 수 있다


def test_kelly_profile_refused_when_running_mode_is_live_even_if_file_says_paper(cfg_dir):
    set_app(cfg_dir, "paper")
    for mode in (Mode.APPROVE, Mode.AUTO):
        with pytest.raises(ProfileNotAllowed, match="LIVE_READINESS"):
            apply_profile(cfg_dir, "kelly", mode=mode)
    assert load_config(cfg_dir).strategy.sizing.mode == "all_in"
    apply_profile(cfg_dir, "half_kelly", mode=Mode.PAPER)  # 별칭
    assert load_config(cfg_dir).strategy.paper_only


def test_set_profile_script_refuses_with_reason_when_cli_mode_is_approve(cfg_dir, tmp_path, monkeypatch, capsys):
    from scripts import set_profile
    from toss_trader.ledger import Ledger

    set_app(cfg_dir, "paper", base=tmp_path)
    db = load_config(cfg_dir).app.paths.db_path
    db.parent.mkdir(parents=True)
    ledger = Ledger.open(db)
    ledger.set_state("mode", "approve")  # `toss-trader mode approve`로 바꿔 둔 상태
    ledger.close()
    monkeypatch.setattr(sys, "argv", ["set_profile.py", "kelly", "--config-dir", str(cfg_dir), "--no-restart"])
    assert set_profile.main() == 2
    err = capsys.readouterr().err
    assert "성향을 바꾸지 않았습니다" in err and "페이퍼 전용" in err and "approve" in err
    assert load_config(cfg_dir).strategy.sizing.mode == "all_in"

    ledger = Ledger.open(db)
    ledger.set_state("mode", "paper")
    ledger.close()
    assert set_profile.main() == 0 and load_config(cfg_dir).strategy.paper_only


def test_cli_mode_approve_refused_while_kelly_profile_is_selected(cfg_dir, tmp_path, capsys):
    from toss_trader.control import main
    from toss_trader.ledger import Ledger

    set_app(cfg_dir, "paper", base=tmp_path)
    apply_profile(cfg_dir, "kelly")
    assert main(["--config-dir", str(cfg_dir), "mode", "approve"]) == 2
    assert "페이퍼 전용" in capsys.readouterr().err
    assert main(["--config-dir", str(cfg_dir), "mode", "paper"]) == 0
    ledger = Ledger.open(load_config(cfg_dir).app.paths.db_path)
    assert ledger.get_state("mode") == "paper"
    ledger.close()
    apply_profile(cfg_dir, "stable")
    assert main(["--config-dir", str(cfg_dir), "mode", "approve"]) == 0  # 기존 성향은 전과 같다


# ---------------------------------------------------------------- 트레이더: 주문은 기존 위험 게이트를 거친다


def kelly_world(tmp_path, *, risk=None, **kw):
    w = World(tmp_path, **kw)
    strategy = w.config.strategy.model_copy(update={
        "version": "1.3.0k", "sizing": Sizing(mode="half_kelly"), "rebalance": RebalanceRule(min_interval_days=0)})
    w.config = w.config.model_copy(update={"strategy": strategy, **({"risk": risk} if risk else {})})
    w.app.cfg = w.config
    return w


def write_kelly(w, stats, hh, mm, day=DAY1):
    at = datetime(day.year, day.month, day.day, hh, mm, tzinfo=KST)
    write_insights(w.insights, day, at=at)
    m = kelly_market(stats)
    m.update(date=day.isoformat(), generated_at=at.isoformat())
    write_insight(w.insights, "market", day, m)


@pytest.fixture
def gate_calls(monkeypatch):
    """위험 게이트(risk.evaluate) 호출을 기록한다. 원래 함수는 그대로 부른다."""
    calls = []
    real = trader_main.evaluate

    def spy(req, ctx, risk):
        result = real(req, ctx, risk)
        calls.append((req.side, req.qty, req.intent_id, result.approved))
        return result

    monkeypatch.setattr(trader_main, "evaluate", spy)
    return calls


CYCLES = [time(10, 0), time(10, 15), time(10, 30)]


async def test_entry_add_and_reduce_orders_all_pass_through_risk_gate(tmp_path, gate_calls):
    w = kelly_world(tmp_path, decision_times=CYCLES, start=(9, 0))
    await w.app.startup()

    write_kelly(w, stats_for(0.55), 9, 50)
    await w.tick_at(10, 0, 1)  # 목표 55% → 2주 매수
    [buy] = w.intents()
    assert (buy["side"], buy["qty"], buy["state"]) == ("BUY", 2, IntentState.ACCEPTED)
    w.paper.on_trade("496080", 26_100, 5)
    await w.drain()
    assert w.ledger.position("496080").qty == 2

    write_kelly(w, stats_for(0.80), 10, 5)
    await w.tick_at(10, 15, 1)  # 목표 80% → 1주 더 (REBALANCE_UP)
    add = [i for i in w.intents() if i["intent_id"] != buy["intent_id"]]
    assert [(i["side"], i["qty"], i["state"]) for i in add] == [("BUY", 1, IntentState.ACCEPTED)]
    w.paper.on_trade("496080", 26_100, 5)
    await w.drain()
    assert w.ledger.position("496080").qty == 3

    write_kelly(w, stats_for(0.30), 10, 20)
    await w.tick_at(10, 30, 1)  # 목표 30% → 1주 매도 (REBALANCE_DOWN)
    sell = [i for i in w.intents() if i["side"] == "SELL"]
    assert [(i["qty"], i["limit_price"], i["state"]) for i in sell] == [(1, 26_100, IntentState.ACCEPTED)]
    w.paper.on_trade("496080", 26_105, 5)
    await w.drain()
    assert w.ledger.position("496080").qty == 2 == w.paper.holdings["496080"]

    # 세 주문 모두 위험 게이트가 평가했고, 게이트의 승인 결과가 주문 기록에 남았다
    assert [(side, qty, ok_) for side, qty, _, ok_ in gate_calls] == [("BUY", 2, True), ("BUY", 1, True), ("SELL", 1, True)]
    assert {iid for _, _, iid, _ in gate_calls} == {i["intent_id"] for i in w.intents()}
    assert all(json.loads(i["risk_result_json"])["approved"] is True for i in w.intents())
    assert w.ledger.strategy_cash() == w.paper.cash
    w.ledger.check_invariant()

    rows = w.ledger.conn.execute("SELECT decision, layers_json, reason_codes FROM evidence_dossiers ORDER BY id").fetchall()
    assert [(r[0], json.loads(r[2])) for r in rows] == [
        ("BUY", ["KELLY_ENTRY"]), ("BUY", ["REBALANCE_UP"]), ("SELL", ["REBALANCE_DOWN"])]
    assert all({"K1", "K2"} <= set(json.loads(r[1])) for r in rows)
    card = (tmp_path / "reports" / "evidence" / "20261103.md").read_text(encoding="utf-8")
    assert card.count("K1 켈리 비중") == 3 and "REBALANCE_DOWN" in card and "허용 폭" in card


async def test_rebalance_orders_stay_inside_daily_order_limit(tmp_path, gate_calls):
    w = kelly_world(tmp_path, decision_times=CYCLES, start=(9, 0), risk=RiskConfig(max_orders_per_day=1))
    await w.app.startup()
    write_kelly(w, stats_for(0.55), 9, 50)
    await w.tick_at(10, 0, 1)
    w.paper.on_trade("496080", 26_100, 5)
    await w.drain()
    assert w.ledger.position("496080").qty == 2

    write_kelly(w, NEGATIVE, 10, 5)  # 목표 0 → 전량 매도를 내려 하지만 하루 주문 수 한도(1건)를 이미 썼다
    await w.tick_at(10, 15, 1)
    sell = [i for i in w.intents() if i["side"] == "SELL"]
    assert len(sell) == 1 and sell[0]["state"] == IntentState.REJECTED
    assert "MAX_ORDERS_PER_DAY" in sell[0]["risk_result_json"]
    assert gate_calls[-1][:2] == ("SELL", 2) and gate_calls[-1][3] is False
    assert w.ledger.position("496080").qty == 2 and w.alerts("RISK_REJECTED") == 1
    assert len(w.paper.orders) == 1  # 게이트가 거부한 주문은 브로커에 가지 않았다


async def test_kill_switch_blocks_kelly_orders_at_the_gate(tmp_path, gate_calls):
    w = kelly_world(tmp_path)
    write_kelly(w, stats_for(0.55), 14, 41)
    await w.app.startup()
    w.app.kill.activate("test")
    await w.tick_at(15, 0, 1)
    [intent] = w.intents()
    assert intent["state"] == IntentState.REJECTED and "KILL_SWITCH" in intent["risk_result_json"]
    assert gate_calls == [("BUY", 2, intent["intent_id"], False)] and not w.paper.orders


async def test_kelly_strategy_never_buys_in_live_mode(tmp_path, gate_calls):
    w = kelly_world(tmp_path, mode=Mode.APPROVE, live_trading=True)
    write_kelly(w, stats_for(0.55), 14, 41)
    await w.app.startup()
    assert w.alerts("PAPER_ONLY_STRATEGY") == 1  # 시작할 때 이유를 알린다
    await w.tick_at(15, 0, 1)
    decision, reasons = w.ledger.conn.execute("SELECT decision, reason_codes FROM evidence_dossiers").fetchone()
    assert decision == "HOLD" and json.loads(reasons) == ["PAPER_ONLY_STRATEGY"]
    assert w.intents() == [] and gate_calls == []
    # 판단을 건너뛰고 매수 신호가 직접 들어와도 주문을 만들지 않는다
    assert await w.app.handle_signal(Signal("496080", "BUY", 1, 26_105, None), None) is None
    assert w.intents() == [] and gate_calls == []
    # 매도는 막지 않는다: 위험 게이트까지 간다(보유가 없어 게이트가 거부)
    await w.app.handle_signal(Signal("496080", "SELL", 1, 26_100, None, "MANUAL_SELL"), None)
    assert [(side, ok_) for side, _, _, ok_ in gate_calls] == [("SELL", False)]

    stable = World(tmp_path / "stable", mode=Mode.APPROVE, live_trading=True)
    await stable.app.startup()
    assert stable.alerts("PAPER_ONLY_STRATEGY") == 0  # 기존 성향은 영향 없음


async def test_profile_request_for_kelly_applies_in_paper(tmp_path):
    w = World(tmp_path, start=(10, 0))
    for f in ("risk", "strategy", "app", "news"):
        shutil.copy(ROOT / "config" / f"{f}.example.toml", tmp_path / "config" / f"{f}.example.toml")
    await w.app.startup()
    w.ledger.set_state("profile_requested", json.dumps({"profile": "kelly", "at": w.clock().isoformat()}))
    await w.tick_at(10, 0, 1)
    assert w.app.restart_requested and w.alerts("PROFILE_CHANGED") == 1
    assert load_config(tmp_path / "config").strategy.paper_only
