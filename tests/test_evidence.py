import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from toss_trader.config import ForecastRule, MarketRules, OverseasRule, StrategyConfig
from toss_trader.evidence import Decision, EvidenceInputs, decide, render_markdown, save_dossier
from toss_trader.insights.events import EventCheck
from toss_trader.insights.reader import InsightRead, InsightStatus
from toss_trader.ledger import Ledger
from toss_trader.market_data import Quote

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 11, 3, 15, 0, 0, tzinfo=KST)
CFG = StrategyConfig()
FIX = Path(__file__).parent / "fixtures"
QL = [0.01] + [round(0.05 * i, 2) for i in range(1, 20)] + [0.99]


def item(name, status, value, threshold, passed, detail=""):
    return {"name": name, "status": status, "value": value, "threshold": threshold, "passed": passed,
            "data_time": "2026-11-02", "detail": detail}


def market_data(**over):
    items = {
        "kospi_regime": item("kospi_regime", "active", "4812", "4655", True),
        "flow": item("flow", "active", 1_200_000_000_000, -2_800_000_000_000, True),
        "overseas": item("overseas", "active", "0.4", "-2.0", True, "SPY"),
        "fx": item("fx", "shadow", "0.6", "1.5", True),
        "volatility": item("volatility", "active", 0.142, 0.24, True),
    }
    for k, v in over.items():
        items[k] = {**items[k], **v}
    return {"date": "2026-11-03", "generated_at": "2026-11-03T14:30:00+09:00", "etf_ma20": "25640",
            "etf_ma60": "24980", "etf_last_close": "26050", "items": items}


def forecast_data(median=0.011, q10=-0.024, q90=0.043):
    qs = []
    for q in QL:  # q10·median·q90을 지나는 단조 분위수
        if q <= 0.1:
            qs.append(q10 - (0.1 - q))
        elif q <= 0.5:
            qs.append(q10 + (median - q10) * (q - 0.1) / 0.4)
        elif q <= 0.9:
            qs.append(median + (q90 - median) * (q - 0.5) / 0.4)
        else:
            qs.append(q90 + (q - 0.9))
    import math
    qs = [math.log1p(x) for x in qs]
    return {"date": "2026-11-03", "generated_at": "2026-11-03T14:41:00+09:00", "status": "OK",
            "model_size": "123M", "quantile_levels": QL, "quantiles": qs}


def news_data(risk="MEDIUM", status="OK"):
    return {"date": "2026-11-03", "generated_at": "2026-11-03T14:26:00+09:00", "status": status,
            "market_risk": risk, "summary": "미 금리 경계감, 반도체 실적 기대",
            "drivers": [{"claim": "c", "direction": "negative", "severity": 2, "scope": "market",
                         "evidence_ids": ["n_0412", "n_0418"]}, {"claim": "d", "direction": "positive",
                         "severity": 1, "scope": "market", "evidence_ids": ["n_0431"]}]}


def ok(data, kind):
    return InsightRead(InsightStatus.OK, data, Path(f"{kind}.json"), 10.0)


def inputs(**over):
    base = dict(
        now=NOW,
        symbol="496080",
        name="TIGER 코리아밸류업",
        quote=Quote("496080", 26_105, NOW - timedelta(seconds=2), "ws", False),
        best_ask=26_105,
        best_bid=26_100,
        market=ok(market_data(), "market"),
        news=ok(news_data(), "news"),
        forecast=ok(forecast_data(), "forecast"),
        events=EventCheck(False, [], (date(2026, 11, 5), "FOMC_RESULT"), updated=date(2026, 10, 25)),
        warnings=[],
        trading_suspended=False,
        liquidation_trading=False,
        position_qty=0,
        avg_cost=None,
        buy_budget=80_000,
        commission_rate=Decimal("0.00015"),
        recent_forecast_q90=[],
    )
    base.update(over)
    return EvidenceInputs(**base)


# ---------------------------------------------------------------- BUY


def test_baseline_buy():
    d = decide(inputs(), CFG)
    assert d.decision is Decision.BUY, d.reason_codes
    assert (d.qty, d.limit_price) == (3, 26_105)
    assert d.reason_codes == []


def test_trend_failure_holds_regardless_of_everything_else():
    m = market_data()
    m["etf_ma20"] = "26200"  # 현재가 < MA20
    d = decide(inputs(market=ok(m, "market")), CFG)
    assert d.decision is Decision.HOLD and "L1_FAIL" in d.reason_codes
    m = market_data()
    m["etf_ma60"] = "25700"  # MA20 < MA60
    assert "L1_FAIL" in decide(inputs(market=ok(m, "market")), CFG).reason_codes


def test_trend_boundary_is_strict():
    m = market_data()
    m["etf_ma20"] = "26105"
    assert decide(inputs(market=ok(m, "market")), CFG).decision is Decision.HOLD


def test_news_high_vetoes():
    d = decide(inputs(news=ok(news_data("HIGH"), "news")), CFG)
    assert d.decision is Decision.HOLD and "V1_NEWS_HIGH" in d.reason_codes


@pytest.mark.parametrize(
    "news",
    [
        ok(news_data(status="UNAVAILABLE", risk=None), "news"),
        InsightRead(InsightStatus.STALE, news_data(), Path("n"), 70.0),
        InsightRead(InsightStatus.MISSING, None, Path("n")),
    ],
)
def test_news_unavailable_fails_closed(news):
    d = decide(inputs(news=news), CFG)
    assert d.decision is Decision.HOLD and "V1_NO_DATA" in d.reason_codes


def test_event_day_vetoes_and_stale_events_fail():
    d = decide(inputs(events=EventCheck(True, ["FOMC_RESULT 당일 (2026-11-03)"])), CFG)
    assert d.decision is Decision.HOLD and "V2_EVENT_DAY" in d.reason_codes
    d = decide(inputs(events=EventCheck(None, ["노후"], stale=True)), CFG)
    assert "V2_NO_DATA" in d.reason_codes


def test_stock_warning_vetoes_and_unknown_fails():
    assert "V3_STOCK_STATE" in decide(inputs(warnings=["투자경고"]), CFG).reason_codes
    assert "V3_STOCK_STATE" in decide(inputs(trading_suspended=True), CFG).reason_codes
    assert "V3_NO_DATA" in decide(inputs(warnings=None), CFG).reason_codes


def test_l3_shadow_ignored_regardless_of_result():
    bad = ok(forecast_data(median=-0.05, q10=-0.10, q90=-0.01), "forecast")
    assert decide(inputs(forecast=bad), CFG).decision is Decision.BUY
    missing = InsightRead(InsightStatus.MISSING, None, Path("f"))
    d = decide(inputs(forecast=missing), CFG)
    assert d.decision is Decision.BUY
    assert d.layers["L3"].status == "shadow" and d.layers["L3"].passed is None


def test_l3_active_requires_edge_and_tail():
    cfg = CFG.model_copy(update={"forecast": ForecastRule(status="active")})
    assert decide(inputs(), cfg).decision is Decision.BUY
    weak = ok(forecast_data(median=0.004), "forecast")  # 0.5% + 왕복비용 미만
    assert "L3_FAIL" in decide(inputs(forecast=weak), cfg).reason_codes
    tail = ok(forecast_data(q10=-0.031), "forecast")
    assert "L3_FAIL" in decide(inputs(forecast=tail), cfg).reason_codes
    stale = InsightRead(InsightStatus.STALE, forecast_data(), Path("f"), 31.0)
    assert "L3_NO_DATA" in decide(inputs(forecast=stale), cfg).reason_codes
    failed = ok({**forecast_data(), "status": "FAILED"}, "forecast")
    assert "L3_NO_DATA" in decide(inputs(forecast=failed), cfg).reason_codes


def test_l2_ratio_rule():
    # active 4개 중 1개 실패 → 3/4 통과
    d = decide(inputs(market=ok(market_data(overseas={"passed": False}), "market")), CFG)
    assert d.decision is Decision.BUY and d.layers["L2"].value == "3/4"
    # 2개 실패 → HOLD
    m = market_data(overseas={"passed": False}, flow={"passed": False})
    assert "L2_FAIL" in decide(inputs(market=ok(m, "market")), CFG).reason_codes
    # shadow 항목 실패는 무관
    assert decide(inputs(market=ok(market_data(fx={"passed": False}), "market")), CFG).decision is Decision.BUY


def test_l2_fewer_than_four_active_requires_all():
    cfg = CFG.model_copy(update={"market": MarketRules(overseas=OverseasRule(status="shadow"))})
    d = decide(inputs(market=ok(market_data(flow={"passed": False}), "market")), cfg)
    assert "L2_FAIL" in d.reason_codes  # active 3개면 전부 통과해야 함


def test_l2_active_item_without_data_fails_closed():
    d = decide(inputs(market=ok(market_data(flow={"passed": None}), "market")), CFG)
    assert d.decision is Decision.HOLD and "L2_NO_DATA" in d.reason_codes


def test_stale_market_insight_holds():
    stale = InsightRead(InsightStatus.STALE, market_data(), Path("m"), 50.0)
    d = decide(inputs(market=stale), CFG)
    assert {"L1_NO_DATA", "L2_NO_DATA"} <= set(d.reason_codes)


def test_stale_price_holds():
    d = decide(inputs(quote=Quote("496080", 26_105, NOW - timedelta(seconds=40), "ws", True)), CFG)
    assert d.decision is Decision.HOLD and "PRICE_STALE" in d.reason_codes


def test_all_reason_codes_recorded():
    m = market_data(overseas={"passed": False}, flow={"passed": False})
    m["etf_ma20"] = "26200"
    d = decide(inputs(market=ok(m, "market"), news=ok(news_data("HIGH"), "news"), warnings=["x"]), CFG)
    assert {"L1_FAIL", "L2_FAIL", "V1_NEWS_HIGH", "V3_STOCK_STATE"} <= set(d.reason_codes)


def test_quantity_zero_holds():
    d = decide(inputs(buy_budget=20_000), CFG)
    assert d.decision is Decision.HOLD and "QTY_ZERO" in d.reason_codes
    assert "BUDGET_UNKNOWN" in decide(inputs(buy_budget=None), CFG).reason_codes


def test_limit_price_aligned_to_tick():
    d = decide(inputs(best_ask=26_103, buy_budget=80_000), CFG)
    assert d.limit_price == 26_105
    assert "ORDERBOOK_MISSING" in decide(inputs(best_ask=None), CFG).reason_codes


# ---------------------------------------------------------------- 보유 중 (6.10 청산)


def held(**over):
    return inputs(**{"position_qty": 3, "avg_cost": Decimal("25500"), **over})


def test_held_without_exit_holds():
    d = decide(held(), CFG)
    assert d.decision is Decision.HOLD and d.reason_codes == ["ALREADY_HELD"]


def test_exit_below_ma20():
    m = market_data()
    m["etf_ma20"] = "26200"
    d = decide(held(market=ok(m, "market")), CFG)
    assert d.decision is Decision.SELL and "EXIT_TREND" in d.reason_codes
    assert (d.qty, d.limit_price) == (3, 26_100)


def test_stop_loss_3pct():
    d = decide(held(quote=Quote("496080", 24_735, NOW, "ws", False), best_bid=24_735,
                    avg_cost=Decimal("25500")), CFG)
    assert d.decision is Decision.SELL and "STOP_LOSS" in d.reason_codes  # 25,500 × 0.97 = 24,735


def test_news_and_events_never_trigger_exit():
    d = decide(held(news=ok(news_data("HIGH"), "news"), events=EventCheck(True, ["FOMC"])), CFG)
    assert d.decision is Decision.HOLD


def test_forecast_exit_only_when_active_and_two_days():
    q90_neg = [-0.001, -0.002]
    assert decide(held(recent_forecast_q90=q90_neg), CFG).decision is Decision.HOLD  # shadow
    cfg = CFG.model_copy(update={"exit": CFG.exit.model_copy(update={"forecast_exit_status": "active"})})
    assert "EXIT_FORECAST" in decide(held(recent_forecast_q90=q90_neg), cfg).reason_codes
    assert decide(held(recent_forecast_q90=[0.01, -0.002]), cfg).decision is Decision.HOLD


def test_stop_loss_works_even_if_market_insight_missing():
    d = decide(held(market=InsightRead(InsightStatus.MISSING, None, Path("m")),
                    quote=Quote("496080", 24_000, NOW, "ws", False), best_bid=24_000), CFG)
    assert d.decision is Decision.SELL and "STOP_LOSS" in d.reason_codes


# ---------------------------------------------------------------- 근거 카드


def test_dossier_markdown_snapshot():
    d = decide(inputs(), CFG)
    text = render_markdown(d, risk_line="예산 78,315 / 예비금 유지 / 일일손실 0 / 낙폭 0")
    expected = (FIX / "dossier_buy.md").read_text(encoding="utf-8")
    assert text == expected


def test_dossier_hold_markdown_lists_reasons():
    d = decide(inputs(news=ok(news_data("HIGH"), "news")), CFG)
    text = render_markdown(d)
    assert "판단: HOLD" in text and "V1_NEWS_HIGH" in text and "❌" in text


def test_dossier_json_roundtrip_and_save(tmp_path):
    ledger = Ledger.open(tmp_path / "db.sqlite3")
    d = decide(inputs(), CFG)
    data = json.loads(d.to_json())
    assert data["decision"] == "BUY" and data["layers"]["L1"]["passed"] is True
    did = save_dossier(ledger, d, tmp_path / "reports")
    row = ledger.conn.execute("SELECT decision, strategy_version, symbol, reason_codes FROM evidence_dossiers "
                              "WHERE id=?", (did,)).fetchone()
    assert row == ("BUY", "1.0.0", "496080", "[]")
    md = (tmp_path / "reports" / "evidence" / "20261103.md").read_text(encoding="utf-8")
    assert "[근거 카드]" in md
    save_dossier(ledger, decide(held(), CFG), tmp_path / "reports")  # 같은 날 두 번째 카드는 이어 붙임
    md = (tmp_path / "reports" / "evidence" / "20261103.md").read_text(encoding="utf-8")
    assert md.count("[근거 카드]") == 2


def test_sizing_caps_position_by_equity():
    half = CFG.model_copy(update={"sizing": CFG.sizing.model_copy(update={"max_position_pct": Decimal("50")})})
    assert decide(inputs(), CFG).qty == 3  # 100%: 예산 80,000원 → 3주
    assert decide(inputs(equity=100_000), half).qty == 1  # 50,000원 → 1주
    assert decide(inputs(equity=None), half).qty == 3  # 평가금액을 모르면 예산 기준
    d = decide(inputs(equity=40_000), half)
    assert d.decision is Decision.HOLD and "QTY_ZERO" in d.reason_codes


@pytest.mark.parametrize("bad", ["0", "101"])
def test_sizing_range_validated(bad):
    from toss_trader.config import Sizing

    with pytest.raises(ValueError):
        Sizing(max_position_pct=Decimal(bad))


# ---------------------------------------------------------------- 돌파 매매 (v1.1.0 후보)

BREAKOUT = StrategyConfig.model_validate({"entry": {"rule": "breakout"}})


def _bo_market(high="26000", low="25300", **over):
    m = market_data(**over)
    m.update(etf_high_entry=high, etf_low_exit=low)
    return ok(m, "market")


def test_breakout_buys_above_prior_20_day_high():
    d = decide(inputs(market=_bo_market(high="26100")), BREAKOUT)  # 현재가 26,105 > 26,100
    assert d.decision is Decision.BUY and d.layers["L1"].label == "L1 돌파"
    assert "직전 20일 최고가 26,100" in d.layers["L1"].value


def test_breakout_hold_shows_distance_to_buy_line():
    d = decide(inputs(market=_bo_market(high="27900")), BREAKOUT)
    assert d.decision is Decision.HOLD and "L1_FAIL" in d.reason_codes
    assert "1,796원(+6.9%) 더 오르면 통과" in d.layers["L1"].value


def test_trend_hold_shows_distance_to_ma20():
    m = market_data()
    m["etf_ma20"] = "27536"
    d = decide(inputs(market=ok(m, "market")), CFG)
    assert "MA20보다 1,432원(+5.5%) 더 오르면" in d.layers["L1"].value


def test_market_filter_off_makes_l2_reference_only():
    no_filter = StrategyConfig.model_validate({"entry": {"rule": "breakout", "market_filter": False}})
    bad = _bo_market(high="26100", kospi_regime={"passed": False}, flow={"passed": False})
    assert "L2_FAIL" in decide(inputs(market=bad), BREAKOUT).reason_codes
    d = decide(inputs(market=bad), no_filter)
    assert d.decision is Decision.BUY and d.layers["L2"].status == "shadow"


def test_breakout_exit_on_prior_10_day_low_not_3pct_stop():
    held_in = dict(position_qty=3, avg_cost=Decimal("27000"))  # 이미 −3% 넘게 손실이어도
    d = decide(inputs(market=_bo_market(low="25300"), **held_in), BREAKOUT)
    assert d.decision is Decision.HOLD and d.reason_codes == ["ALREADY_HELD"]  # 10일 최저가 위면 보유
    d = decide(inputs(market=_bo_market(low="26200"), **held_in), BREAKOUT)
    assert d.decision is Decision.SELL and d.reason_codes == ["EXIT_BREAKDOWN"]


@pytest.mark.parametrize("bad", [{"breakout_high_days": 3}, {"breakout_exit_low_days": 200}])
def test_entry_rule_validation(bad):
    with pytest.raises(ValueError):
        StrategyConfig.model_validate({"entry": {"rule": "breakout", **bad}})


# ---------------------------------------------------------------- 보유형 (hold)

HOLD = StrategyConfig.model_validate({"entry": {"rule": "hold", "market_filter": False}})


def test_hold_buys_regardless_of_trend_and_market():
    m = market_data(kospi_regime={"passed": False}, flow={"passed": False})
    m["etf_ma20"], m["etf_ma60"] = "30000", "32000"  # 깊은 하락 추세
    d = decide(inputs(market=ok(m, "market")), HOLD)
    assert d.decision is Decision.BUY and d.layers["L1"].label == "L1 보유" and d.qty == 3


def test_hold_still_respects_vetoes():
    d = decide(inputs(news=ok(news_data("HIGH"), "news")), HOLD)
    assert d.decision is Decision.HOLD and d.reason_codes == ["V1_NEWS_HIGH"]


def test_hold_never_sells_by_strategy():
    m = market_data()
    m["etf_ma20"] = "30000"  # 20일선 아래, −10% 손실이어도
    d = decide(inputs(market=ok(m, "market"), position_qty=3, avg_cost=Decimal("29000")), HOLD)
    assert d.decision is Decision.HOLD and d.reason_codes == ["ALREADY_HELD"]


def test_news_veto_off_makes_news_reference_only():
    hold = StrategyConfig.model_validate({"entry": {"rule": "hold", "market_filter": False},
                                          "veto": {"news_veto": False}})
    d = decide(inputs(news=ok(news_data("HIGH"), "news")), hold)
    assert d.decision is Decision.BUY and d.layers["V1"].status == "shadow"
    assert "V2_EVENT_DAY" in decide(inputs(events=EventCheck(True, ["FOMC_RESULT"], None, updated=date(2026, 10, 25))),
                                    hold).reason_codes  # 이벤트일 거부는 그대로
