import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).parent))
from test_backtest import make_bars, trading_days, wave  # noqa: E402
from test_intraday import D1, RATE, RISK, day_bars  # noqa: E402

from toss_trader.backtest import Bar  # noqa: E402
from toss_trader.intraday import MinuteBar, OrbParams, run_orb  # noqa: E402
from toss_trader.short_term import (  # noqa: E402
    INTRADAY_RULES,
    IntradayRule,
    _orb,
    overnight,
    run_intraday,
    run_next_open,
    vb_next_open,
    write_short_term_report,
)

KST = ZoneInfo("Asia/Seoul")
RULE = {r.key: r for r in INTRADAY_RULES}


def _days(n=30):
    out, d = {}, D1
    for i in range(n):
        while d.weekday() >= 5:
            d += timedelta(days=1)
        up = i % 3 != 0
        out[d] = day_bars(d, {40: (25_000, 25_120, 25_000, 25_100),
                              60: (25_150, 25_400, 25_150, 25_380) if up else (25_000, 25_000, 24_900, 24_940)})
        d += timedelta(days=1)
    return out


def test_generic_engine_reproduces_orb():
    days = _days()
    plain = IntradayRule("orb", "orb", *_orb(30, 1.0, trend_only=False))
    a = run_intraday(days, plain, RISK, commission_rate=RATE)
    b = run_orb(days, OrbParams(), RISK, commission_rate=RATE)
    key = lambda r: [(t.entry_date, t.entry_price, t.exit_price, t.exit_reason, t.pnl) for t in r.round_trips]  # noqa: E731
    assert key(a) == key(b) and a.final_equity == b.final_equity and a.round_trips


def test_orb_trend_filter_skips_down_days():
    days = _days()
    res = run_intraday(days, RULE["orb_trend"], RISK, commission_rate=RATE)
    assert res.round_trips == []  # 평평한 데이터: 전날 종가 = 20일 평균이라 상승 추세 아님


def test_average_revert_buys_dip_and_sells_at_average():
    path = {m: (25_000, 25_010, 24_990, 25_000) for m in range(380)}
    path[70] = (24_850, 24_860, 24_840, 24_850)  # 10:10 평균보다 0.6% 아래 → 매수 24,855+5
    path[71] = (24_900, 25_010, 24_900, 25_000)  # 평균(≈25,000) 회복 → 매도
    res = run_intraday({D1: day_bars(D1, path)}, RULE["avg_revert"], RISK, commission_rate=RATE)
    [t] = res.round_trips
    assert t.exit_reason == "BACK_TO_AVERAGE" and t.exit_price > t.entry_price


def test_volatility_breakout_intraday_target():
    prev, d2 = D1, D1 + timedelta(days=1)
    days = {prev: day_bars(prev, {0: (25_000, 25_200, 24_800, 25_000)}),  # 전날 변동폭 400(25,200−24,800)
            d2: day_bars(d2, {0: (25_000, 25_050, 24_950, 25_000), 100: (25_100, 25_250, 25_100, 25_240)})}
    res = run_intraday(days, RULE["vb_intraday"], RISK, commission_rate=RATE, start=d2)
    [t] = res.round_trips
    assert t.entry_price == 25_200 + 5 and t.exit_reason == "FLAT_BY_CLOSE"  # 목표 25,000 + 0.5×400 = 25,200


def test_next_open_rules():
    days = trading_days(5)
    bars = [Bar(d, Decimal(o), Decimal(h), Decimal(l), Decimal(c)) for d, (o, h, l, c) in zip(days, [
        (25_000, 25_100, 24_900, 25_000), (25_050, 25_200, 25_000, 25_150), (25_300, 25_300, 25_100, 25_200),
        (25_200, 25_400, 25_150, 25_350), (25_400, 25_400, 25_300, 25_300)])]
    on = run_next_open(bars, overnight(bars), RISK, commission_rate=RATE, start=days[0], end=days[-1])
    t = on.round_trips[0]
    assert (t.entry_date, t.exit_date, t.entry_price, t.exit_price) == (days[0], days[1], 25_005, 25_045)
    assert len(on.round_trips) == 4  # 마지막 날은 다음 날이 없어 사지 않음
    vb = run_next_open(bars, vb_next_open(bars), RISK, commission_rate=RATE, start=days[0], end=days[-1])
    # 2일차 목표 25,050 + 0.5×200 = 25,150 ≤ 고가 25,200 → 매수 25,155, 3일차 시가 25,300 − 5에 매도
    assert (vb.round_trips[0].entry_price, vb.round_trips[0].exit_price) == (25_155, 25_295)


def test_report(tmp_path):
    days = _days(40)
    minute = [b for v in days.values() for b in v]
    daily = make_bars(wave(400), trading_days(400))
    path = write_short_term_report(minute, daily, RISK, tmp_path, commission_rate=RATE, symbol="496080")
    text = path.read_text(encoding="utf-8")
    for s in ("## 장중", "## 하루씩 사고팔기", "변동성 돌파 k=0.5", "오버나이트", "시가 범위 5분 돌파", "장중 평균가 회귀",
              "## 결론", "그냥 보유"):
        assert s in text, s
