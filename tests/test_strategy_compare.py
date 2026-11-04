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


# ---------------------------------------------------------------- 해외 ETF 포함


from datetime import date, timedelta  # noqa: E402
from decimal import Decimal  # noqa: E402

from test_backtest import make_bars, trading_days  # noqa: E402

from toss_trader.backtest import Bar, build_us_proxy  # noqa: E402
from toss_trader.strategy_compare import (  # noqa: E402
    Asset,
    breakout_chooser,
    compare_multi,
    hold_chooser,
    run_multi,
)


def _with_us(closes_kr, closes_us):
    data = make_data(closes_kr)
    data.others["us"] = make_bars(closes_us, [b.date for b in data.bars])
    return data


def test_us_proxy_uses_prior_us_session_and_fx_ratio():
    d = lambda s: date.fromisoformat(s)  # noqa: E731
    spy = [Bar(d("2020-01-02"), *(Decimal(x) for x in (100, 101, 99, 100))),
           Bar(d("2020-01-03"), *(Decimal(x) for x in (110, 111, 109, 110)))]
    qqq = [Bar(d("2020-01-02"), *(Decimal(200),) * 4), Bar(d("2020-01-03"), *(Decimal(200),) * 4)]
    ndx = [Bar(d("2020-01-03"), *(Decimal(240_000),) * 4), Bar(d("2020-01-06"), *(Decimal(260_000),) * 4)]
    out, fx = build_us_proxy(spy, qqq, ndx, [d("2020-01-02"), d("2020-01-03"), d("2020-01-06")])
    assert fx
    # 1/2(한국)은 직전 미국 거래일이 없어 제외. 1/3 한국 = 1/2 미국 SPY 100 × (240,000 ÷ QQQ 200)
    assert [(b.date, b.close) for b in out] == [(d("2020-01-03"), Decimal(120_000)), (d("2020-01-06"), Decimal(143_000))]
    no_fx, fx2 = build_us_proxy(spy, None, None, [d("2020-01-06")])
    assert not fx2 and no_fx[0].close == Decimal(110)


def test_single_asset_run_multi_matches_run_rule():
    data = _with_us(wave(700, amp=0.2), wave(700, amp=0.1, period=90))
    days = [b.date for b in data.bars]
    kr = Asset("kr", "kr", data.bars, False)
    us = Asset("us", "us", data.others["us"], True)
    a = run_multi([kr, us], breakout_chooser([kr, us], only="kr"), RISK, start=days[260], end=days[-1],
                  commission_rate=RATE)
    b = run_rule(data, RULE["breakout"], RISK, start=days[260], end=days[-1], commission_rate=RATE)
    assert [(t.entry_date, t.exit_date, t.pnl) for t in a.round_trips] == \
           [(t.entry_date, t.exit_date, t.pnl) for t in b.round_trips]
    assert a.final_equity == b.final_equity


def test_overseas_gains_are_taxed_domestic_are_not():
    rising = [20_000 * (1.001 ** i) for i in range(400)]
    data = _with_us(rising, rising)
    days = [b.date for b in data.bars]
    kr = Asset("kr", "kr", data.bars, False)
    us = Asset("us", "us", data.others["us"], True)
    hk = run_multi([kr, us], hold_chooser("kr"), RISK, start=days[0], end=days[-1], commission_rate=RATE)
    hu = run_multi([kr, us], hold_chooser("us"), RISK, start=days[0], end=days[-1], commission_rate=RATE)
    assert hk.pending_tax == 0 and hu.pending_tax > 0
    assert hu.metrics()["return_after_tax_pct"] < hu.metrics()["return_pct"] == hk.metrics()["return_pct"]


def test_dual_momentum_picks_the_stronger_breakout_and_holds_until_breakdown():
    n = 200
    flat = [20_000.0] * 100
    kr = flat + [20_000 * (1.002 ** i) for i in range(n - 100)]  # 약하게 오름
    us = flat + [20_000 * (1.006 ** i) for i in range(n - 100)]  # 강하게 오름
    data = _with_us(kr, us)
    days = [b.date for b in data.bars]
    both = [Asset("kr", "kr", data.bars, False), Asset("us", "us", data.others["us"], True)]
    res = run_multi(both, breakout_chooser(both), RISK, start=days[0], end=days[-1], commission_rate=RATE)
    assert res.round_trips == [] and res.days_in_market > 0  # 미국을 사서 계속 보유
    assert res.pending_tax > 0  # 보유 종목이 미국(과세)


def test_compare_report_adds_overseas_section_only_with_data(tmp_path):
    plain = make_data(wave(800, amp=0.2))
    text = write_compare_report(plain, CFG, RISK, tmp_path / "a", commission_rate=RATE).read_text(encoding="utf-8")
    assert "해외 ETF 포함" not in text
    data = _with_us(wave(800, amp=0.2), wave(800, amp=0.15, period=120))
    text = write_compare_report(data, CFG, RISK, tmp_path / "b", commission_rate=RATE).read_text(encoding="utf-8")
    for s in ("# 해외 ETF 포함 비교", "한·미 강한 쪽 돌파", "세후 수익률", "미국 보유"):
        assert s in text
    days = [b.date for b in data.bars]
    labels = [label for label, _, _ in compare_multi(data, RISK, start=days[260], end=days[-1], commission_rate=RATE)]
    assert labels == ["한국 돌파", "미국 돌파", "한·미 강한 쪽 돌파", "한국 보유", "미국 보유"]
