import sys
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from toss_trader.config import RiskConfig
from toss_trader.intraday import (
    MinuteBar,
    OrbParams,
    by_day,
    load_minutes_csv,
    run_orb,
    save_minutes_csv,
    write_intraday_report,
)

KST = ZoneInfo("Asia/Seoul")
RISK = RiskConfig()
RATE = Decimal("0.00015")
P = OrbParams()  # 범위 30분, 목표 +1%, 하루 2번


def day_bars(d: date, path: dict[int, tuple[int, int, int, int]], base: int = 25_000) -> list[MinuteBar]:
    """09:00부터 15:19까지 1분봉. path에 없는 분은 base에서 ±50 범위로 평평하게."""
    out = []
    for m in range(0, 380):
        at = datetime(d.year, d.month, d.day, 9, 0, tzinfo=KST) + timedelta(minutes=m)
        o, h, l, c = path.get(m, (base, base + 50, base - 50, base))
        out.append(MinuteBar(at, o, h, l, c))
    return out


D1 = date(2026, 11, 2)


def test_breakout_then_take_profit():
    bars = day_bars(D1, {40: (25_000, 25_120, 25_000, 25_100),        # 09:40 종가 25,100 > 범위 최고 25,050 → 매수 25,105
                         60: (25_150, 25_400, 25_150, 25_380)})       # 목표 25,105×1.01=25,356 → 25,360 도달
    res = run_orb({D1: bars}, P, RISK, commission_rate=RATE)
    [t] = res.round_trips
    assert (t.entry_price, t.exit_price, t.exit_reason, t.qty) == (25_105, 25_360, "TAKE_PROFIT", 3)
    assert t.pnl == 3 * (25_360 - 25_105) - t.costs and res.final_equity == RISK.initial_capital_krw + t.pnl


def test_stop_at_range_low_and_same_bar_is_stop():
    bars = day_bars(D1, {40: (25_000, 25_120, 25_000, 25_100),
                         50: (25_000, 25_400, 24_900, 25_000)})  # 같은 봉에 목표·손절 둘 다 → 손절
    [t] = run_orb({D1: bars}, OrbParams(max_trades_per_day=1), RISK, commission_rate=RATE).round_trips
    assert t.exit_reason == "STOP_RANGE_LOW" and t.exit_price == 24_950 - 5 and t.pnl < 0


def test_flat_by_close_and_never_overnight():
    bars = day_bars(D1, {40: (25_000, 25_200, 25_000, 25_150)})  # 돌파 후 횡보
    for i, b in enumerate(bars):
        if i > 40:
            bars[i] = MinuteBar(b.at, 25_150, 25_170, 25_130, 25_150)
    [t] = run_orb({D1: bars}, P, RISK, commission_rate=RATE).round_trips
    assert t.exit_reason == "FLAT_BY_CLOSE" and t.exit_date == t.entry_date == D1
    assert t.exit_price == 25_150 - 5


def test_max_trades_and_last_entry():
    path = {40: (25_000, 25_120, 25_000, 25_100), 41: (25_000, 25_000, 24_900, 24_950),   # 매수 후 바로 손절
            50: (25_000, 25_120, 25_000, 25_100), 51: (25_000, 25_000, 24_900, 24_950),   # 두 번째
            60: (25_000, 25_120, 25_000, 25_100), 61: (25_000, 25_000, 24_900, 24_950)}   # 세 번째는 안 함
    res = run_orb({D1: day_bars(D1, path)}, P, RISK, commission_rate=RATE)
    assert len(res.round_trips) == 2
    late = {340: (25_000, 25_120, 25_000, 25_100)}  # 14:40 돌파 → 14:30 이후라 매수 안 함
    assert run_orb({D1: day_bars(D1, late)}, P, RISK, commission_rate=RATE).round_trips == []


def test_days_are_independent_no_lookahead():
    d2 = D1 + timedelta(days=1)
    a = {D1: day_bars(D1, {40: (25_000, 25_120, 25_000, 25_100), 60: (25_150, 25_400, 25_150, 25_380)})}
    b = {**a, d2: day_bars(d2, {40: (25_000, 25_120, 25_000, 25_100)}, base=20_000)}
    ra = run_orb(a, P, RISK, commission_rate=RATE)
    rb = run_orb(b, P, RISK, commission_rate=RATE, end=D1)
    assert ra.round_trips == rb.round_trips


def test_auction_bars_ignored_and_csv_roundtrip(tmp_path):
    bars = day_bars(D1, {})
    bars.append(MinuteBar(datetime(2026, 11, 2, 15, 25, tzinfo=KST), 1, 99_999, 1, 1))
    assert len(by_day(bars)[D1]) == 380
    save_minutes_csv(tmp_path / "m.csv", bars)
    assert load_minutes_csv(tmp_path / "m.csv") == bars


def test_report(tmp_path):
    days = {}
    d = D1
    for i in range(40):
        while d.weekday() >= 5:
            d += timedelta(days=1)
        up = i % 3 != 0
        days[d] = day_bars(d, {40: (25_000, 25_120, 25_000, 25_100),
                               60: (25_150, 25_400, 25_150, 25_380) if up else (25_000, 25_000, 24_900, 24_950)})
        d += timedelta(days=1)
    bars = [b for v in days.values() for b in v]
    path = write_intraday_report(bars, RISK, tmp_path, commission_rate=RATE, symbol="496080")
    text = path.read_text(encoding="utf-8")
    for s in ("개발 구간: 설정별 비교", "검증 구간", "그냥 보유", "매도 이유별", "목표가 도달", "주의: 40거래일은 짧다"):
        assert s in text, s
    with pytest.raises(ValueError):
        write_intraday_report(bars[:380 * 3], RISK, tmp_path, commission_rate=RATE, symbol="496080")


async def test_fetch_minute_bars_pages_until_exhausted():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts.backfill import fetch_minute_bars

    from toss_trader.models import CandlePage

    def page(start, n, nxt):
        return CandlePage.model_validate({"candles": [
            {"time": (start + timedelta(minutes=i)).isoformat(), "openPrice": 1, "highPrice": 2, "lowPrice": 1,
             "closePrice": 2} for i in range(n)], "nextBefore": nxt})

    t0 = datetime(2026, 11, 2, 9, 0, tzinfo=KST)
    pages = {None: page(t0 + timedelta(minutes=3), 3, "p2"), "p2": page(t0, 3, None)}
    calls = []

    async def fetch(before):
        calls.append(before)
        return pages[before]

    bars = await fetch_minute_bars(fetch)
    assert calls == [None, "p2"] and len(bars) == 6 and bars[0].at == t0 and bars[0].at.time() == time(9, 0)
