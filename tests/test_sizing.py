"""하프 켈리 목표 비중과 리밸런싱 판단 (sizing.py) — 순수 함수 단위 테스트. 합성 데이터만 쓴다."""

import math
import random
from datetime import date, timedelta
from decimal import Decimal

import pytest

from toss_trader.config import KellyRule, RebalanceRule, StrategyConfig
from toss_trader.sizing import TRADING_DAYS, ReturnStats, kelly_weight, plan_rebalance, return_stats

RULE = KellyRule()
CAP = Decimal("100")
TODAY = date(2026, 11, 3)


def closes_from(rets, start=25_000.0):
    out = [start]
    for r in rets:
        out.append(out[-1] * math.exp(r))
    return out


def noisy(n, mean, sd, seed=1):
    """평균·표준편차가 정확히 (mean, sd)인 로그수익률 n개."""
    rng = random.Random(seed)
    xs = [rng.gauss(0, 1) for _ in range(n)]
    m = sum(xs) / n
    s = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))
    return [mean + sd * (x - m) / s for x in xs]


def stats(mean, sd, n=250):
    return ReturnStats(True, "", n, 60, mean, sd * sd, "2026-11-02")


# ---------------------------------------------------------------- 수익률 통계


def test_return_stats_uses_separate_windows():
    rets = noisy(190, 0.0, 0.03, seed=2) + noisy(60, 0.001, 0.01, seed=3)
    s = return_stats(closes_from(rets), RULE, as_of=date(2026, 11, 2))
    assert s.ok and (s.n_mean, s.n_var) == (250, 60) and s.as_of == "2026-11-02"
    assert s.var == pytest.approx(0.01**2, rel=1e-6)  # 분산은 최근 60개만
    assert s.mean == pytest.approx(sum(rets) / 250, abs=1e-12)  # 평균은 250개 전부


def test_return_stats_insufficient_samples():
    s = return_stats(closes_from(noisy(59, 0.001, 0.01)), RULE)
    assert not s.ok and s.reason == "INSUFFICIENT_SAMPLES" and s.n_mean == 59
    assert return_stats([], RULE).reason == "INSUFFICIENT_SAMPLES"


def test_return_stats_zero_variance():
    s = return_stats(closes_from([0.001] * 100), RULE)  # 매일 똑같이 오름 → 분산 0
    assert not s.ok and s.reason == "ZERO_VARIANCE"
    assert not return_stats([25_000] * 100, RULE).ok


@pytest.mark.parametrize("bad", [0, -5, float("nan"), float("inf"), "x", None])
def test_return_stats_bad_price(bad):
    px = closes_from(noisy(100, 0.001, 0.01))
    px[50] = bad
    s = return_stats(px, RULE)
    assert not s.ok and s.reason == "BAD_PRICE"


def test_stats_roundtrip_and_tampered_json_is_rejected():
    s = stats(0.0004, 0.012)
    assert ReturnStats.from_json(s.to_json()) == s
    assert not ReturnStats.from_json(None).ok
    assert not ReturnStats.from_json({"ok": True}).ok
    assert not ReturnStats.from_json({**s.to_json(), "var": 0.0}).ok
    assert not ReturnStats.from_json({**s.to_json(), "mean": float("nan")}).ok


# ---------------------------------------------------------------- 켈리 목표 비중


def test_kelly_normal_matches_formula():
    sd = 0.25 / math.sqrt(TRADING_DAYS)  # 연 변동성 25%
    mean = 0.08 / TRADING_DAYS  # 연 로그수익률 8%
    k = kelly_weight(stats(mean, sd), RULE, cap_pct=CAP)
    sample = mean + sd * sd / 2 - 0.025 / TRADING_DAYS
    expect = 0.5 * (0.5 * sample) / (sd * sd)  # 배수 0.5 × (축소 0.5 × 표본 초과수익) ÷ 분산
    assert k.ok and k.excess_source == "history"
    assert float(k.weight) == pytest.approx(expect, abs=1e-4) and 0 < k.weight < 1
    assert k.f_star == pytest.approx(expect / 0.5)
    assert k.vol_annual == pytest.approx(0.25)
    assert k.sample_excess_annual == pytest.approx(sample * TRADING_DAYS)


def test_kelly_expected_return_is_capped():
    sd = 0.30 / math.sqrt(TRADING_DAYS)
    k = kelly_weight(stats(0.60 / TRADING_DAYS, sd), RULE, cap_pct=CAP)  # 최근 1년 +60%여도
    assert k.excess_source == "history_capped" and k.used_excess_annual == pytest.approx(0.06)
    assert float(k.weight) == pytest.approx(0.5 * 0.06 / 0.09, abs=1e-4)  # 0.5 × 6% ÷ 30%²


def test_kelly_multiplier_scales_weight():
    s = stats(0.10 / TRADING_DAYS, 0.30 / math.sqrt(TRADING_DAYS))
    w = {m: kelly_weight(s, KellyRule(multiplier=Decimal(m)), cap_pct=CAP).weight for m in ("0.25", "0.5", "1.0")}
    assert w["0.25"] < w["0.5"] < w["1.0"]
    assert float(w["1.0"]) == pytest.approx(2 * float(w["0.5"]), abs=2e-4)


def test_kelly_negative_expected_return_is_zero():
    k = kelly_weight(stats(-0.10 / TRADING_DAYS, 0.01), RULE, cap_pct=CAP)
    assert k.ok and k.weight == 0 and k.reason == "NEGATIVE_EDGE" and k.f_star < 0  # 공매도 없음
    # 수익률이 양수여도 무위험 수익률보다 낮으면 0
    assert kelly_weight(stats(0.01 / TRADING_DAYS, 0.001), RULE, cap_pct=CAP).weight == 0


def test_kelly_cap_is_min_of_both_limits_and_never_leveraged():
    calm = stats(0.30 / TRADING_DAYS, 0.05 / math.sqrt(TRADING_DAYS))  # 변동성이 아주 작아 f*가 1을 크게 넘음
    k = kelly_weight(calm, RULE, cap_pct=CAP)
    assert k.f_star > 5 and k.weight == Decimal("1.0000")
    assert kelly_weight(calm, RULE, cap_pct=Decimal("70")).weight == Decimal("0.7000")
    assert kelly_weight(calm, KellyRule(max_weight_pct=Decimal("40")), cap_pct=Decimal("70")).weight == Decimal("0.4000")
    assert kelly_weight(calm, KellyRule(max_weight_pct=Decimal("90")), cap_pct=Decimal("50")).weight == Decimal("0.5000")


def test_kelly_insufficient_or_abnormal_inputs_are_zero():
    for bad in (
        return_stats(closes_from(noisy(30, 0.001, 0.01)), RULE),  # 표본 부족
        return_stats(closes_from([0.001] * 100), RULE),  # 분산 0
        ReturnStats(True, "", 250, 60, 0.001, 0.0),  # 분산 0이 ok로 들어와도
        ReturnStats(True, "", 250, 60, float("nan"), 1e-4),
        ReturnStats(True, "", 250, 60, 0.001, float("inf")),
        ReturnStats.from_json({"garbage": 1}),
    ):
        k = kelly_weight(bad, RULE, cap_pct=CAP)
        assert not k.ok and k.weight == 0 and k.reason


def test_kelly_weight_always_between_zero_and_cap():
    rng = random.Random(11)
    for _ in range(500):
        s = stats(rng.uniform(-0.01, 0.01), rng.uniform(1e-4, 0.08))
        cap = Decimal(rng.randint(1, 100))
        rule = KellyRule(multiplier=Decimal(str(rng.choice([0.25, 0.5, 1]))), max_weight_pct=Decimal(rng.randint(1, 100)))
        k = kelly_weight(s, rule, cap_pct=cap)
        assert Decimal(0) <= k.weight <= min(cap, rule.max_weight_pct) / 100 <= 1


def test_forecast_can_only_lower_the_weight():
    s = stats(0.08 / TRADING_DAYS, 0.25 / math.sqrt(TRADING_DAYS))
    base = kelly_weight(s, RULE, cap_pct=CAP)
    high = kelly_weight(s, RULE, cap_pct=CAP, forecast_daily_log=0.01)  # 예측이 더 낙관적 → 그대로
    low = kelly_weight(s, RULE, cap_pct=CAP, forecast_daily_log=0.00005)
    neg = kelly_weight(s, RULE, cap_pct=CAP, forecast_daily_log=-0.002)
    assert high.weight == base.weight and high.excess_source == "history"
    assert 0 < low.weight < base.weight and low.excess_source == "forecast"
    assert neg.weight == 0
    assert not kelly_weight(s, RULE, cap_pct=CAP, forecast_daily_log=float("nan")).ok


def test_kelly_rule_rejects_leverage_and_bad_windows():
    for bad in (dict(multiplier=Decimal("1.5")), dict(multiplier=Decimal("0")), dict(max_weight_pct=Decimal("150")),
                dict(var_window_days=300), dict(min_samples=5), dict(shrinkage=Decimal("1.2"))):
        with pytest.raises(ValueError):
            KellyRule(**bad)
    with pytest.raises(ValueError):
        RebalanceRule(band_pct=Decimal("0"))
    assert StrategyConfig().sizing.mode == "all_in" and not StrategyConfig().paper_only


# ---------------------------------------------------------------- 리밸런싱

REB = RebalanceRule()  # 폭 10%, 최소 간격 5일, 최소 거래 10,000원
PRICE, EQUITY = 5_000, 100_000  # 한 주 = 5%


def plan(target, qty, *, price=PRICE, equity=EQUITY, rule=REB, last=None, today=TODAY, max_weight=Decimal(1)):
    return plan_rebalance(target_weight=Decimal(str(target)), qty=qty, price=price, equity=equity, rule=rule,
                          today=today, last_trade=last, max_weight=max_weight)


def test_rebalance_inside_band_does_nothing():
    for target in (0.42, 0.50, 0.58):  # 현재 50%, 폭 ±10%
        p = plan(target, 10)
        assert (p.action, p.qty, p.reason) == ("NONE", 0, "IN_BAND")
        assert p.current_weight == Decimal("0.5") and p.band == Decimal("0.1")


def test_rebalance_buys_up_to_target_without_crossing_it():
    p = plan(0.63, 10)  # 현재 50% → 목표 63%: 12.6주 → 12주
    assert (p.action, p.qty, p.reason, p.target_qty) == ("BUY", 2, "REBALANCE_UP", 12)
    assert plan(0.60, 10).action == "BUY"  # 정확히 폭만큼 벗어나면 거래
    assert plan(0.63, 12).action == "NONE"  # 맞춘 뒤에는 다시 거래하지 않는다


def test_rebalance_sells_down_to_target_without_crossing_it():
    p = plan(0.37, 10)  # 현재 50% → 목표 37%: 7.4주 → 8주(목표 아래로 내려가지 않는 최소 매도)
    assert (p.action, p.qty, p.reason, p.target_qty) == ("SELL", 2, "REBALANCE_DOWN", 8)
    assert plan(0.37, 8).action == "NONE"
    # 팔고 난 비중이 상한을 넘지 않게: 상한 37% → 7주
    assert plan(0.37, 10, max_weight=Decimal("0.37")).target_qty == 7


def test_rebalance_ignores_less_than_one_share_difference():
    # 한 주가 26%를 차지하는 작은 계좌: 설정 폭 10%보다 한 주 비중이 크므로 한 주 비중이 폭이 된다
    p = plan(0.45, 1, price=26_000)  # 현재 26%, 차이 19% < 한 주 26%
    assert (p.action, p.reason) == ("NONE", "SUB_SHARE")
    assert p.band == p.share_weight == Decimal("0.26")
    assert plan(0.10, 1, price=26_000).reason == "SUB_SHARE"  # 줄이는 쪽도 한 주 미만이면 그대로
    assert plan(0.20, 0, price=26_000).action == "NONE"  # 목표가 한 주에 못 미치면 사지 않는다
    up = plan(0.53, 1, price=26_000)  # 차이 27% ≥ 한 주
    assert (up.action, up.qty, up.target_qty) == ("BUY", 1, 2)


def test_rebalance_does_not_flip_flop_around_the_band_edge():
    """목표가 경계 근처에서 흔들려도, 한 번 맞춘 뒤에는 한 주 이상 더 벗어나야 다시 거래한다."""
    qty, trades = 1, 0
    for target in [0.53, 0.50, 0.53, 0.49, 0.54, 0.51, 0.53, 0.47, 0.55] * 5:
        p = plan(target, qty, price=26_000)
        if p.action != "NONE":
            trades += 1
            qty = p.target_qty
    assert trades == 1 and qty == 2


def test_rebalance_min_interval_blocks_increase_but_not_decrease():
    recent = TODAY - timedelta(days=3)
    assert plan(0.70, 10, last=recent).reason == "MIN_INTERVAL"
    assert plan(0.70, 10, last=TODAY - timedelta(days=5)).action == "BUY"
    assert plan(0.70, 10, last=None).action == "BUY"
    assert plan(0.30, 10, last=recent).action == "SELL"  # 줄이는 쪽은 기다리지 않는다
    assert plan(0.70, 10, last=TODAY + timedelta(days=1)).reason == "MIN_INTERVAL"  # 날짜가 이상하면 늘리지 않는다
    assert plan(0.70, 10, last=recent, rule=RebalanceRule(min_interval_days=0)).action == "BUY"


def test_rebalance_min_trade_amount():
    rule = RebalanceRule(band_pct=Decimal("1"), min_trade_krw=10_000)
    assert plan(0.56, 10, rule=rule).reason == "MIN_TRADE"  # 1주 = 5,000원 < 10,000원
    assert plan(0.60, 10, rule=rule).action == "BUY"  # 2주 = 10,000원
    assert plan(0.44, 10, rule=rule).reason == "MIN_TRADE"


def test_rebalance_target_zero_sells_everything():
    p = plan(0, 1, price=26_000, last=TODAY, rule=RebalanceRule(band_pct=Decimal("50"), min_trade_krw=10**6))
    assert (p.action, p.qty, p.reason, p.target_qty) == ("SELL", 1, "EXIT_TO_ZERO", 0)
    assert plan(0, 0).action == "NONE"


@pytest.mark.parametrize("kw", [dict(price=0), dict(equity=0), dict(equity=-1), dict(qty=-1)])
def test_rebalance_bad_input_does_nothing(kw):
    args = dict(target=0.5, qty=0)
    args.update(kw)
    assert plan(**args).reason == "BAD_INPUT"
    assert plan(1.5, 0).reason == "BAD_INPUT" and plan(-0.1, 3).reason == "BAD_INPUT"


def test_rebalance_result_never_exceeds_target_on_buy():
    rng = random.Random(5)
    for _ in range(500):
        price, equity = rng.randrange(1_000, 60_000, 5), rng.randint(50_000, 500_000)
        qty = rng.randint(0, equity // price)
        target = Decimal(rng.randint(0, 100)) / 100
        p = plan(target, qty, price=price, equity=equity, rule=RebalanceRule(min_trade_krw=0, min_interval_days=0))
        after = Decimal(p.target_qty * price) / equity
        if p.action == "BUY":
            assert p.qty >= 1 and after <= target
        elif p.action == "SELL":
            assert 1 <= p.qty <= qty and (after >= target or p.target_qty == 0 or after <= 1)
            assert abs(after - target) < p.band or target == 0
        else:
            assert p.qty == 0 and p.target_qty == qty
