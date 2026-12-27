"""하프 켈리 성향 백테스트와, 기존 성향 3종의 백테스트 결과가 바뀌지 않았다는 회귀 테스트. 합성 데이터만 쓴다."""

import hashlib
import json
import math
import random
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from toss_trader.backtest import Bar, BacktestData, apply_params, run_backtest, run_kelly_compare, write_kelly_report
from toss_trader.config import RiskConfig, StrategyConfig
from toss_trader.insights.market_job import DailyBar, FlowDay, MarketInputs, compute_snapshot
from toss_trader.profiles import PROFILES, configs_for

RATE = Decimal("0.00015")


def trading_days(n, start=date(2019, 1, 2)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _q(v):
    return Decimal(str(int(round(v / 5)) * 5))


def regime_data(n=900, seed=7):
    """오르내림이 섞이고 중간에 변동성이 큰 구간이 있는 합성 시세(시드 고정). 회귀 기준값을 뽑은 데이터다."""
    rng = random.Random(seed)
    days = trading_days(n)
    bars, kospi, flows, spy = [], [], [], []
    px, k, s = 25000.0, 2500.0, 400.0
    for i, d in enumerate(days):
        regime = math.sin(2 * math.pi * i / 220)
        vol = 0.007 + (0.018 if 380 <= i < 470 else 0.0)
        r = 0.0006 * regime + rng.gauss(0, vol)
        o = px * math.exp(rng.gauss(0, vol / 3))
        px = px * math.exp(r)
        hi, lo = max(o, px) * (1 + abs(rng.gauss(0, vol / 2))), min(o, px) * (1 - abs(rng.gauss(0, vol / 2)))
        bars.append(Bar(d, _q(o), _q(hi), _q(lo), _q(px)))
        k *= math.exp(0.0004 * regime + rng.gauss(0, 0.006))
        s *= math.exp(0.0003 + rng.gauss(0, 0.008))
        kospi.append(DailyBar(d, Decimal(str(round(k, 2)))))
        spy.append(DailyBar(d, Decimal(str(round(s, 2)))))
        flows.append(FlowDay(d, int(rng.gauss(0, 3e11) + 2e11 * regime)))
    return BacktestData(bars=bars, kospi=kospi, flows=flows, spy=spy, events=None, forecasts={})


def trending_data(n=760, seed=3, tail_scale=1.0):
    """꾸준히 오르다가 변동성이 커지는 구간(430~520일)과 내리는 구간(640~700일)이 있는 합성 시세. 한 주 ≈ 5~6%."""
    rng = random.Random(seed)
    days = trading_days(n)
    bars, kospi, flows, spy = [], [], [], []
    px = 5000.0
    for i, d in enumerate(days):
        vol = 0.022 if 430 <= i < 520 else 0.007
        drift = -0.002 if 640 <= i < 700 else 0.0009
        o = px
        px *= math.exp(drift + rng.gauss(0, vol))
        bars.append(Bar(d, _q(o), _q(max(o, px) * 1.003), _q(min(o, px) * 0.997), _q(px)))
        kospi.append(DailyBar(d, Decimal(2500 + i)))
        spy.append(DailyBar(d, Decimal(str(400 + i * 0.1))))
        flows.append(FlowDay(d, 1000 + i))
    if tail_scale != 1.0:  # 뒤쪽(미래)을 망가뜨린 사본
        cut = 600
        bars = bars[:cut] + [Bar(b.date, _q(b.open * Decimal(str(tail_scale))), _q(b.high * Decimal(str(tail_scale))),
                                 _q(b.low * Decimal(str(tail_scale))), _q(b.close * Decimal(str(tail_scale))))
                             for b in bars[cut:]]
    return BacktestData(bars=bars, kospi=kospi, flows=flows, spy=spy, events=None, forecasts={})


def digest(obj):
    return hashlib.sha256(json.dumps(obj, default=str, sort_keys=True).encode()).hexdigest()[:16]


def run(data, cfg, risk, start=270, end=None):
    days = [b.date for b in data.bars]
    return run_backtest(data, cfg, risk, start=days[start], end=days[end if end is not None else -1],
                        commission_rate=RATE)


KELLY, KRISK = configs_for(PROFILES["kelly"])
KELLY_HOLD = apply_params(KELLY, {"entry.rule": "hold", "entry.market_filter": False})  # 청산 규칙 없이 리밸런싱만


# ---------------------------------------------------------------- 기존 성향 3종: 결과가 바뀌지 않았다

# 하프 켈리 작업 전 코드(main ab5745f)로 regime_data()를 돌려 뽑은 값. 이 값이 바뀌면 기존 성향의 동작이 바뀐 것이다.
GOLDEN = {
    "stable": dict(net_pnl=-1435, max_drawdown_pct=4.27, round_trips=13, total_costs=300, exposure_pct=19.2,
                   drawdown_halt_days=0, daily_loss_halt_days=0, decisions="f35ef10f6fe68b8d",
                   equity="1478fcbbae4776d9", trips="100fb1d6831756ff"),
    "aggressive": dict(net_pnl=-17026, max_drawdown_pct=21.82, round_trips=10, total_costs=196, exposure_pct=34.7,
                       drawdown_halt_days=0, daily_loss_halt_days=2, decisions="3d626296db7035e5",
                       equity="61b4c49828e577b5", trips="293fe596b95b3d50"),
    "hold": dict(net_pnl=-19677, max_drawdown_pct=28.5, round_trips=0, total_costs=12, exposure_pct=100.0,
                 drawdown_halt_days=0, daily_loss_halt_days=0, decisions="19d50386d6364a52",
                 equity="3e08aef0c94e2802", trips="4f53cda18c2baa0c"),
}


@pytest.fixture(scope="module")
def regime():
    return regime_data()


@pytest.mark.parametrize("key", ["stable", "aggressive", "hold"])
def test_existing_profiles_backtest_unchanged(regime, key):
    cfg, risk = configs_for(PROFILES[key])
    assert cfg.sizing.mode == "all_in" and not cfg.paper_only
    res = run(regime, cfg, risk, start=280)
    m = res.metrics()
    got = {k: m[k] for k in ("net_pnl", "max_drawdown_pct", "round_trips", "total_costs", "exposure_pct",
                             "drawdown_halt_days", "daily_loss_halt_days")}
    got.update(decisions=digest(res.decisions), equity=digest(res.equity_curve),
               trips=digest([t.__dict__ for t in res.round_trips]))
    assert got == GOLDEN[key]


def test_existing_profiles_ignore_kelly_settings(regime):
    """all_in에서는 [kelly]·[rebalance] 값을 바꿔도 결과가 같다(새 설정이 기존 성향에 새지 않는다)."""
    cfg, risk = configs_for(PROFILES["stable"])
    tweaked = apply_params(cfg, {"kelly.multiplier": "1.0", "kelly.shrinkage": "1", "rebalance.band_pct": "30",
                                 "rebalance.min_interval_days": 0})
    a, b = run(regime, cfg, risk, start=280, end=520), run(regime, tweaked, risk, start=280, end=520)
    assert a.decisions == b.decisions and a.equity_curve == b.equity_curve


# ---------------------------------------------------------------- 하프 켈리 성향


@pytest.fixture(scope="module")
def trending():
    return trending_data()


@pytest.fixture(scope="module")
def kelly_hold_run(trending):
    return run(trending, KELLY_HOLD, KRISK)


def test_kelly_backtest_rebalances_in_whole_shares_with_consistent_accounting(trending, kelly_hold_run):
    res = kelly_hold_run
    reasons = {t.exit_reason for t in res.round_trips}
    assert "REBALANCE_DOWN" in reasons and "KELLY_EXIT" in reasons  # 일부만 줄이는 매도와 목표 0 전량 매도
    buy_reasons = {r for _, d, rs in res.decisions if d == "BUY" for r in rs}
    assert "KELLY_ENTRY" in buy_reasons
    assert all(isinstance(q, int) and q >= 1 and px % 5 == 0 and fee > 0 for _, _, q, px, fee in res.fills)

    # 체결 내역을 처음부터 다시 따라가면 날마다 현금 + 보유 평가 = 평가자산이다
    closes = {b.date: int(b.close) for b in trending.bars}
    by_day: dict = {}
    for f in res.fills:
        by_day.setdefault(f[0], []).append(f)
    cash, qty, partial = res.initial, 0, 0
    for day, equity in res.equity_curve:
        for _, side, n, px, fee in by_day.get(day, []):
            if side == "BUY":
                cash -= n * px + fee
                qty += n
                assert cash >= KRISK.cash_reserve_krw  # 현금 예비금 아래로 사지 않는다
                assert qty * px <= equity + n * 5  # 레버리지 없음(평가자산을 넘겨 사지 않는다)
            else:
                assert n <= qty
                partial += n < qty
                cash += n * px - fee
                qty -= n
        assert equity == cash + qty * closes[day] and qty >= 0
    assert partial >= 1  # 전량이 아닌 매도가 실제로 있었다

    m = res.metrics()
    assert m["orders"] == len(res.fills) == sum(d == "BUY" for _, d, _ in res.decisions) + len(res.round_trips)
    assert sum(t.qty for t in res.round_trips) == sum(n for _, side, n, _, _ in res.fills if side == "SELL")
    # 수수료: 매도마다 실은 비용 + 아직 들고 있는 주식의 매수 수수료 = 전체 수수료 = 체결 수수료 합
    assert res.total_costs == sum(t.costs for t in res.round_trips) + res.open_position_costs
    assert res.total_costs == sum(fee for *_, fee in res.fills)
    assert 0 < m["avg_weight_pct"] < m["exposure_pct"] <= 100


def test_kelly_weight_cap_limits_position(trending, kelly_hold_run):
    """비중 상한 30%: 매수 직후 비중이 30%를 넘지 않고, 평균 비중도 상한 없는 쪽보다 낮다."""
    res = run(trending, apply_params(KELLY_HOLD, {"kelly.max_weight_pct": "30"}), KRISK)
    equity = dict(res.equity_curve)
    qty = 0
    for day, side, n, px, _ in res.fills:
        qty += n if side == "BUY" else -n
        if side == "BUY":
            assert qty * px <= 0.30 * equity[day] + px  # 지정가와 종가 차이(1틱)만큼의 여유
    assert res.fills and res.metrics()["avg_weight_pct"] < kelly_hold_run.metrics()["avg_weight_pct"]


def test_kelly_backtest_has_no_lookahead():
    a = run(trending_data(), KELLY_HOLD, KRISK, end=599)
    b = run(trending_data(tail_scale=0.3), KELLY_HOLD, KRISK, end=599)  # 600일째부터 미래를 망가뜨림
    assert a.decisions == b.decisions and a.equity_curve == b.equity_curve
    c = run(trending_data(), KELLY, KRISK, end=599)
    d = run(trending_data(tail_scale=0.3), KELLY, KRISK, end=599)
    assert c.decisions == d.decisions


def test_snapshot_kelly_stats_use_only_days_before_today():
    data = trending_data()
    closes = [DailyBar(b.date, b.close, b.high, b.low) for b in data.bars]
    today = data.bars[500].date
    gen = datetime(today.year, today.month, today.day, 14, 30)

    def snap(etf):
        return compute_snapshot(MarketInputs(today, etf, [], [], [], [], None), KELLY, generated_at=gen).to_json()

    honest = snap(closes[:500])["extra"]["kelly"]
    with_future = snap(closes)["extra"]["kelly"]  # 오늘·미래 봉이 섞여 들어와도
    assert honest == with_future and honest["ok"] and honest["as_of"] == data.bars[499].date.isoformat()
    assert (honest["n_mean"], honest["n_var"]) == (250, 60)
    # all_in 성향의 시장 지표에는 켈리 값이 들어가지 않는다(기존 파일 형식 그대로)
    plain = compute_snapshot(MarketInputs(today, closes[:500], [], [], [], [], None), StrategyConfig(), generated_at=gen)
    assert "kelly" not in plain.to_json()["extra"]


def test_kelly_multiplier_orders_average_weight(trending):
    avg = {}
    for mult in ("0.25", "0.5", "1.0"):
        avg[mult] = run(trending, apply_params(KELLY_HOLD, {"kelly.multiplier": mult}), KRISK).metrics()["avg_weight_pct"]
    assert avg["0.25"] < avg["0.5"] <= avg["1.0"]


def test_kelly_holds_less_than_all_in_under_same_entry_rule(trending):
    stable, srisk = configs_for(PROFILES["stable"])
    k, s = run(trending, KELLY, KRISK).metrics(), run(trending, stable, srisk).metrics()
    assert k["avg_weight_pct"] < s["avg_weight_pct"]
    assert "orders" in s and "avg_weight_pct" in s


def test_kelly_compare_rows_and_report(tmp_path, trending):
    days = [b.date for b in trending.bars]
    rows = run_kelly_compare(trending, StrategyConfig(), RiskConfig(), start=days[270], end=days[420],
                             commission_rate=RATE, multipliers=("0.25", "0.5"), bands=("10", "30"))
    assert [r.name.split(" ")[0] for r in rows[:3]] == ["안정형", "공격형", "보유형"]
    assert sum(r.is_kelly for r in rows) == 4 and all("배수" in r.name for r in rows if r.is_kelly)
    path = write_kelly_report(trending, StrategyConfig(), RiskConfig(), tmp_path, commission_rate=RATE,
                              start=days[270], multipliers=("0.5",), bands=("10",))
    text = path.read_text(encoding="utf-8")
    assert path.name.startswith("kelly-") and "개발 구간만 사용" in text
    for word in ("안정형", "공격형", "보유형", "하프 켈리형 배수 0.5 · 폭 10%", "평균 비중", "주문 수", "수수료"):
        assert word in text
    assert not list((tmp_path / "backtest").glob(".validation-*.lock"))  # 검증 구간 잠금을 건드리지 않는다
