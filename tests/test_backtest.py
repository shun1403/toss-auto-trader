import math
from datetime import date, timedelta
from decimal import Decimal

import pytest

from toss_trader.backtest import (
    Bar,
    BacktestData,
    ValidationLockError,
    interval_coverage,
    load_bars_csv,
    max_drawdown_pct,
    run_ablation,
    run_backtest,
    save_bars_csv,
    splice_proxy,
    split_periods,
    write_report,
)
from toss_trader.config import RiskConfig, StrategyConfig
from toss_trader.insights.market_job import DailyBar, FlowDay

CFG = StrategyConfig()
RISK = RiskConfig()
RATE = Decimal("0.00015")


def trading_days(n, start=date(2022, 1, 3)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def make_bars(closes, days):
    out = []
    for d, c in zip(days, closes):
        c = Decimal(str(round(c / 5) * 5))
        out.append(Bar(d, c, c + 50, c - 50, c))
    return out


def make_data(closes, n=None):
    n = n or len(closes)
    days = trading_days(n)
    bars = make_bars(closes, days)
    kospi = [DailyBar(d, Decimal(2500 + i)) for i, d in enumerate(days)]  # 꾸준한 상승 국면
    flows = [FlowDay(d, 1000 + i) for i, d in enumerate(days)]
    spy = [DailyBar(d, Decimal(400 + i * 0.1)) for i, d in enumerate(days)]
    return BacktestData(bars=bars, kospi=kospi, flows=flows, spy=spy, events=None, forecasts={})


def wave(n, base=25000.0, amp=0.15, period=160, drift=0.0002):
    return [base * math.exp(drift * i) * (1 + amp * math.sin(2 * math.pi * i / period)) for i in range(n)]


def test_split_periods_two_thirds():
    days = trading_days(300)
    dev, val = split_periods(days)
    assert len(dev) == 200 and len(val) == 100 and dev[-1] < val[0]


def test_max_drawdown_pct():
    assert max_drawdown_pct([100, 120, 90, 130, 117]) == pytest.approx(25.0)
    assert max_drawdown_pct([100, 101]) == 0


def test_trades_follow_trend_with_costs_and_integer_shares():
    data = make_data(wave(700))
    days = [b.date for b in data.bars]
    res = run_backtest(data, CFG, RISK, start=days[260], end=days[-1], commission_rate=RATE)
    assert res.round_trips, "추세 파동에서 거래가 있어야 한다"
    for t in res.round_trips:
        assert isinstance(t.qty, int) and t.qty >= 1
        assert t.exit_date > t.entry_date
        assert t.costs > 0
    assert res.total_costs == sum(t.costs for t in res.round_trips) + res.open_position_costs
    assert res.final_equity == res.equity_curve[-1][1]
    # 첫 판단 이전에는 아무 것도 하지 않는다 (워밍업)
    assert res.round_trips[0].entry_date >= days[260]


def test_no_lookahead():
    closes = wave(600)
    data = make_data(closes)
    days = [b.date for b in data.bars]
    cut = days[450]
    a = run_backtest(data, CFG, RISK, start=days[260], end=cut, commission_rate=RATE)
    tampered = make_data(closes[:451] + [c * 0.3 for c in closes[451:]])  # 미래를 망가뜨림
    b = run_backtest(tampered, CFG, RISK, start=days[260], end=cut, commission_rate=RATE)
    assert a.decisions == b.decisions


def test_intraday_stop_loss_uses_low():
    closes = wave(500, amp=0.12)
    data = make_data(closes)
    days = [b.date for b in data.bars]
    base = run_backtest(data, CFG, RISK, start=days[260], end=days[-1], commission_rate=RATE)
    entry = next(t for t in base.round_trips)
    # 매수 다음 날 저가를 −5%로 만든다 → 장중 손절
    i = days.index(entry.entry_date) + 1
    b = data.bars[i]
    data.bars[i] = Bar(b.date, b.open, b.high, (b.close * Decimal("0.95")).quantize(Decimal(1)), b.close)
    res = run_backtest(data, CFG, RISK, start=days[260], end=days[-1], commission_rate=RATE)
    stopped = next(t for t in res.round_trips if t.entry_date == entry.entry_date)
    assert stopped.exit_date == days[i] and stopped.exit_reason == "STOP_LOSS_INTRADAY"
    assert stopped.pnl < 0


def test_halt_conditions_are_counted_not_applied():
    data = make_data(wave(700, amp=0.25))
    days = [b.date for b in data.bars]
    res = run_backtest(data, CFG, RISK, start=days[260], end=days[-1], commission_rate=RATE)
    assert res.drawdown_halt_days >= 0
    assert "drawdown_halt_days" in res.metrics()


def test_ablation_variants_and_report(tmp_path):
    data = make_data(wave(700))
    days = [b.date for b in data.bars]
    rows = run_ablation(data, CFG, RISK, start=days[260], end=days[-1], commission_rate=RATE)
    names = [r.variant for r in rows]
    assert names == ["L1", "L1+L2", "L1+L2+V2", "L1+L2+L3+V2"]
    assert rows[-1].skipped_reason  # 예측 데이터가 없으면 L3 조합은 건너뜀
    m = rows[1].result.metrics()
    for key in ("net_pnl", "max_drawdown_pct", "round_trips", "win_rate", "profit_factor", "cost_share"):
        assert key in m

    path = write_report(data, CFG, RISK, tmp_path, commission_rate=RATE, warmup=260, notes=["합성 데이터"])
    text = path.read_text(encoding="utf-8")
    assert path.name == "1.0.0.md"
    assert "검증 구간" in text and "합격 기준" in text and "L1+L2" in text
    assert ("합격" in text) or ("불합격" in text)
    # 검증 구간은 한 번만 평가한다
    with pytest.raises(ValidationLockError):
        write_report(data, CFG, RISK, tmp_path, commission_rate=RATE, warmup=260)
    write_report(data, CFG, RISK, tmp_path, commission_rate=RATE, warmup=260, force=True)


def test_interval_coverage():
    import math as m

    q = [0.01] + [round(0.05 * i, 2) for i in range(1, 20)] + [0.99]
    fc = {date(2024, 1, d): [m.log1p(-0.05 + 0.1 * lv) for lv in q] for d in range(1, 11)}
    realized = {date(2024, 1, d): (0.0 if d <= 8 else 0.2) for d in range(1, 11)}
    cov = interval_coverage(fc, realized, q)
    assert cov["n"] == 10 and cov["coverage"] == pytest.approx(0.8)
    assert cov["in_target_range"] is True


def test_splice_proxy_scales_to_etf_level():
    days = trading_days(10)
    proxy = make_bars([80000 + i * 100 for i in range(10)], days)
    etf = make_bars([26000, 26100, 26200], days[7:])
    spliced, factor = splice_proxy(proxy, etf)
    assert [b.date for b in spliced] == days
    assert spliced[7].close == Decimal(26000)
    assert spliced[6].close == (proxy[6].close * factor).quantize(Decimal(1))
    assert spliced[0].close < Decimal(26000)


def test_csv_roundtrip(tmp_path):
    bars = make_bars([100, 101, 102], trading_days(3))
    save_bars_csv(tmp_path / "x.csv", bars)
    assert load_bars_csv(tmp_path / "x.csv") == bars


def test_backtest_script_end_to_end(tmp_path):
    import csv
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts.backtest import emit_forecast_inputs, load_data

    days = trading_days(700)
    closes = wave(700)
    d = tmp_path / "data"
    save_bars_csv(d / "496080.csv", make_bars(closes[400:], days[400:]))
    save_bars_csv(d / "069500.csv", make_bars([c * 3.3 for c in closes], days))
    save_bars_csv(d / "KOSPI.csv", make_bars([2500 + i for i in range(700)], days))
    save_bars_csv(d / "SPY.csv", make_bars([400 + i * 0.1 for i in range(700)], days))
    with (d / "flows_KOSPI.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "net_krw"])
        w.writerows((x.isoformat(), 1000 + i) for i, x in enumerate(days))
    data, notes = load_data(d, tmp_path)
    assert len(data.bars) == 700 and "KODEX 200" in notes[0]
    assert data.bars[400].close == make_bars(closes[400:401], days[400:401])[0].close
    n = emit_forecast_inputs(data, tmp_path / "fi", step=50, warmup=300)
    assert n == 8 and len(list((tmp_path / "fi").glob("*.json"))) == 8
    path = write_report(data, CFG, RISK, tmp_path / "reports", commission_rate=RATE, notes=notes)
    assert "KODEX 200" in path.read_text(encoding="utf-8")


# ---------------------------------------------------------------- v1.1.0 분석 도구


def test_report_includes_loss_analysis_and_buy_and_hold(tmp_path):
    data = make_data(wave(700))
    text = write_report(data, CFG, RISK, tmp_path, commission_rate=RATE).read_text(encoding="utf-8")
    assert "손실 원인 분석 — 개발 구간" in text and "손실 원인 분석 — 검증 구간" in text
    assert "매수 후 보유" in text and "| 연도 |" in text and "| 청산 사유 |" in text
    assert "데이터 시작일: 가격 2022-01-03 · KOSPI 2022-01-03" in text


def test_yearly_breakdown_and_exit_reasons_add_up():
    from toss_trader.backtest import exit_reason_stats, yearly_breakdown

    data = make_data(wave(700))
    days = [b.date for b in data.bars]
    res = run_backtest(data, CFG, RISK, start=days[260], end=days[-1], commission_rate=RATE)
    years = yearly_breakdown(res)
    assert [y["year"] for y in years] == sorted({d.year for d, _ in res.equity_curve})
    assert sum(y["trips"] for y in years) == len(res.round_trips)
    # 연도별 수익률을 이어 붙이면 전체 수익률
    total = 1.0
    for y in years:
        total *= 1 + y["return_pct"] / 100
    assert (total - 1) * 100 == pytest.approx(res.metrics()["return_pct"], abs=0.1)
    reasons = exit_reason_stats(res)
    assert sum(r["count"] for r in reasons) == len(res.round_trips)
    assert sum(r["pnl"] for r in reasons) == sum(t.pnl for t in res.round_trips)


def test_drawdown_episodes_and_time_in_market():
    from toss_trader.backtest import BacktestResult, drawdown_episodes, time_in_market_pct

    d = trading_days(8)
    res = BacktestResult(initial=100, equity_curve=list(zip(d, [100, 110, 99, 112, 112, 100, 90, 95])))
    eps = drawdown_episodes(res)
    assert eps[0] == {"peak": d[4], "trough": d[6], "recovered": None, "depth_pct": pytest.approx(19.64, abs=0.01)}
    assert eps[1]["peak"] == d[1] and eps[1]["recovered"] == d[3] and eps[1]["depth_pct"] == 10.0
    assert time_in_market_pct(res) == 0.0
    assert time_in_market_pct(BacktestResult(initial=1)) == 0.0


def test_buy_and_hold():
    from toss_trader.backtest import buy_and_hold

    data = make_data([100, 120, 90, 130], n=4)
    d = [b.date for b in data.bars]
    bh = buy_and_hold(data, d[0], d[-1])
    assert bh["return_pct"] == pytest.approx(30.0) and bh["max_drawdown_pct"] == pytest.approx(25.0)
    assert buy_and_hold(data, d[0], d[0]) == {"return_pct": 0.0, "max_drawdown_pct": 0.0}


def test_auto_start_waits_for_all_inputs_plus_warmup():
    from toss_trader.backtest import analysis_days, auto_start

    data = make_data(wave(700))
    days = [b.date for b in data.bars]
    data.kospi = data.kospi[100:]  # 지수가 늦게 시작
    data.flows = data.flows[150:]  # 수급은 더 늦게
    assert auto_start(data, 260) == days[150 + 260]
    got = analysis_days(data, 260, auto_start(data, 260))
    assert got[0] == days[410] and got[-1] == days[-1]
    with pytest.raises(ValueError):
        analysis_days(data, 260, days[-5])


def test_report_with_start_evaluates_only_later_days(tmp_path):
    data = make_data(wave(700))
    days = [b.date for b in data.bars]
    text = write_report(data, CFG, RISK, tmp_path, commission_rate=RATE, start=days[400]).read_text(encoding="utf-8")
    assert f"개발 구간: {days[400]}" in text


def test_apply_params_validates():
    from toss_trader.backtest import apply_params

    cfg = apply_params(CFG, {"exit.stop_loss_pct": "5", "sizing.max_position_pct": "50"})
    assert cfg.exit.stop_loss_pct == Decimal("5") and cfg.sizing.max_position_pct == Decimal("50")
    assert CFG.exit.stop_loss_pct == Decimal("3.0")  # 원본은 그대로
    with pytest.raises(KeyError):
        apply_params(CFG, {"exit.no_such": 1})


def test_sweep_uses_dev_only_and_never_locks(tmp_path):
    from toss_trader.backtest import write_sweep_report

    data = make_data(wave(700))
    grid = {"exit.stop_loss_pct": ["3", "5"], "trend.ma_short": [20, 60], "trend.ma_long": [60]}
    path = write_sweep_report(data, CFG, RISK, tmp_path, commission_rate=RATE, grid=grid)
    text = path.read_text(encoding="utf-8")
    assert "개발 구간만 사용" in text and "과적합" in text
    assert text.count("\n| ✅ |") + text.count("\n| · |") == 2  # ma_short ≥ ma_long 조합은 제외
    assert not list((tmp_path / "backtest").glob(".validation-*.lock"))
    # 탐색 후에도 검증 평가는 그대로 1회 가능
    write_report(data, CFG, RISK, tmp_path, commission_rate=RATE)


def test_sweep_results_use_dev_period_only():
    from toss_trader.backtest import run_sweep

    closes = wave(700)
    data = make_data(closes)
    days = [b.date for b in data.bars]
    dev, _ = split_periods(days[260:])
    a = run_sweep(data, CFG, RISK, grid={"exit.stop_loss_pct": ["3"]}, start=dev[0], end=dev[-1], commission_rate=RATE)
    tampered = make_data(closes[: 260 + len(dev)] + [c * 0.3 for c in closes[260 + len(dev):]])
    b = run_sweep(tampered, CFG, RISK, grid={"exit.stop_loss_pct": ["3"]}, start=dev[0], end=dev[-1],
                  commission_rate=RATE)
    assert a[0].metrics == b[0].metrics


def test_smaller_position_reduces_drawdown():
    from toss_trader.backtest import apply_params

    data = make_data(wave(700, amp=0.25))
    days = [b.date for b in data.bars]
    full = run_backtest(data, CFG, RISK, start=days[260], end=days[-1], commission_rate=RATE).metrics()
    half_cfg = apply_params(CFG, {"sizing.max_position_pct": "50"})
    half = run_backtest(data, half_cfg, RISK, start=days[260], end=days[-1], commission_rate=RATE).metrics()
    assert half["round_trips"] > 0
    assert half["max_drawdown_pct"] < full["max_drawdown_pct"]


def test_pct_drawdown_limit_counts_relative_to_peak():
    data = make_data(wave(700, amp=0.25))
    days = [b.date for b in data.bars]
    fixed = run_backtest(data, CFG, RISK, start=days[260], end=days[-1], commission_rate=RATE)
    loose = RISK.model_copy(update={"max_drawdown_pct": Decimal("50")})
    pct = run_backtest(data, CFG, loose, start=days[260], end=days[-1], commission_rate=RATE)
    assert pct.drawdown_halt_days <= fixed.drawdown_halt_days
    assert pct.drawdown_halt_days == 0


# ---------------------------------------------------------------- 돌파 매매: 실제 판단 코드 = 비교 백테스트 규칙


def test_live_breakout_rule_matches_compare_backtest_trade_for_trade():
    """실제 트레이더가 쓰는 decide() 경로의 돌파 매매가 비교 백테스트(strategy_compare)와 거래 하나하나까지 같다."""
    from toss_trader.strategy_compare import RULES, run_rule

    cfg = StrategyConfig.model_validate({"entry": {"rule": "breakout", "market_filter": False}})
    closes = wave(800, amp=0.2)
    data = make_data(closes)
    for i, b in enumerate(data.bars):  # 고가·저가에 변화를 줘서 종가와 다르게
        data.bars[i] = Bar(b.date, b.open, b.close + 30 + (i % 7) * 10, b.close - 30 - (i % 5) * 10, b.close)
    days = [b.date for b in data.bars]
    live = run_backtest(data, cfg, RISK, start=days[260], end=days[-1], commission_rate=RATE, use_events=False)
    ref = run_rule(data, next(r for r in RULES if r.key == "breakout"), RISK, start=days[260], end=days[-1],
                   commission_rate=RATE)
    assert live.round_trips, "돌파 거래가 있어야 한다"
    strip = [(t.entry_date, t.exit_date, t.qty, t.entry_price, t.exit_price, t.pnl) for t in live.round_trips]
    assert strip == [(t.entry_date, t.exit_date, t.qty, t.entry_price, t.exit_price, t.pnl) for t in ref.round_trips]
    assert live.final_equity == ref.final_equity


def test_backtest_script_loads_us_etf_with_proxy(tmp_path):
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts.backtest import load_us_etf

    days = trading_days(300)
    d = tmp_path / "data"
    spy = make_bars([400 + i for i in range(300)], days)
    assert load_us_etf(d, spy, days)[0] == []  # 파일 없으면 생략
    save_bars_csv(d / "360750.csv", make_bars([20_000 + i * 50 for i in range(100)], days[200:]))
    save_bars_csv(d / "QQQ.csv", make_bars([300] * 300, days))
    save_bars_csv(d / "133690.csv", make_bars([60_000] * 300, days))
    bars, notes = load_us_etf(d, spy, days)
    assert bars[-1].close == Decimal(20_000 + 99 * 50) and bars[0].date == days[1]  # 첫날은 직전 미국 거래일 없음
    assert len(bars) == 299 and "133690" in notes[0]


def test_live_hold_rule_matches_buy_and_hold_backtest():
    from toss_trader.strategy_compare import RULES, run_rule

    cfg = StrategyConfig.model_validate({"entry": {"rule": "hold", "market_filter": False}})
    data = make_data(wave(700, amp=0.2))
    days = [b.date for b in data.bars]
    live = run_backtest(data, cfg, RISK, start=days[260], end=days[-1], commission_rate=RATE, use_events=False)
    ref = run_rule(data, next(r for r in RULES if r.key == "buy_hold"), RISK, start=days[260], end=days[-1],
                   commission_rate=RATE)
    assert live.round_trips == [] and live.final_equity == ref.final_equity
