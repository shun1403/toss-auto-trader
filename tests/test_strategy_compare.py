import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_backtest import CFG, RATE, RISK, make_data, wave  # noqa: E402

from toss_trader.backtest import split_periods  # noqa: E402
from toss_trader.strategy_compare import (  # noqa: E402
    RULES,
    compare,
    rolling_max_before,
    rolling_min_before,
    rsi,
    run_rule,
    sma,
    write_compare_report,
)

RULE = {r.key: r for r in RULES}


def test_indicators():
    assert sma([1, 2, 3, 4], 2) == [None, 1.5, 2.5, 3.5]
    assert rolling_max_before([5, 1, 7, 2, 3], 2) == [None, None, 5, 7, 7]
    assert rolling_min_before([5, 1, 7, 2, 3], 2) == [None, None, 1, 1, 2]
    r = rsi([10, 11, 12, 13, 14], 2)
    assert r[:2] == [None, None] and r[2] == 100.0  # 계속 오르면 100
    r = rsi([10, 9, 8, 7], 2)
    assert r[2] == 0.0
    r = rsi([10, 11, 10, 11, 10], 2)
    assert 0 < r[4] < 50  # 마지막이 하락 → 50 아래


@pytest.mark.parametrize("key", ["mean_reversion", "breakout", "buy_hold"])
def test_rules_trade_with_integer_shares_and_costs(key):
    data = make_data(wave(700, amp=0.2))
    days = [b.date for b in data.bars]
    res = run_rule(data, RULE[key], RISK, start=days[260], end=days[-1], commission_rate=RATE)
    assert res.equity_curve and res.equity_curve[0][0] == days[260]
    for t in res.round_trips:
        assert isinstance(t.qty, int) and t.qty >= 1 and t.costs > 0 and t.exit_date > t.entry_date
    if key == "buy_hold":
        assert res.round_trips == [] and res.metrics()["exposure_pct"] > 99
    else:
        assert res.round_trips, f"{key}: 파동에서 거래가 있어야 한다"
    assert res.total_costs == sum(t.costs for t in res.round_trips) + res.open_position_costs


@pytest.mark.parametrize("key", ["mean_reversion", "breakout"])
def test_rules_do_not_look_ahead(key):
    closes = wave(700, amp=0.2)
    data = make_data(closes)
    days = [b.date for b in data.bars]
    cut = 500
    a = run_rule(data, RULE[key], RISK, start=days[260], end=days[cut], commission_rate=RATE)
    tampered = make_data(closes[: cut + 1] + [c * 0.3 for c in closes[cut + 1:]])
    b = run_rule(tampered, RULE[key], RISK, start=days[260], end=days[cut], commission_rate=RATE)
    assert a.round_trips == b.round_trips and a.equity_curve == b.equity_curve


def test_compare_includes_current_strategy_and_all_rules():
    data = make_data(wave(700))
    days = [b.date for b in data.bars]
    out = compare(data, CFG, RISK, start=days[260], end=days[-1], commission_rate=RATE)
    assert [label for label, _, _ in out] == ["추세 추종 (지금 v1.0.0)", "평균 회귀", "돌파 매매", "그냥 보유"]
    assert all("exposure_pct" in res.metrics() for _, _, res in out)


def test_compare_report_has_all_periods_and_never_locks(tmp_path):
    data = make_data(wave(800, amp=0.2))
    path = write_compare_report(data, CFG, RISK, tmp_path, commission_rate=RATE, notes=["합성 데이터"])
    text = path.read_text(encoding="utf-8")
    for s in ("## 전체", "## 개발 구간", "## 검증 구간", "평균 회귀", "돌파 매매", "그냥 보유", "연도별 수익률", "합성 데이터"):
        assert s in text
    days = [b.date for b in data.bars][260:]
    dev, val = split_periods(days)
    assert f"## 개발 구간: {dev[0]} ~ {dev[-1]}" in text
    assert not list((tmp_path / "backtest").glob(".validation-*.lock"))
