import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from toss_trader.us_intraday import (
    ET,
    US_RULES,
    UsBar,
    load_us_minutes,
    run_us,
    save_us_minutes,
    us_days,
    write_us_intraday_report,
)

RULE = {r.key: r for r in US_RULES}
D = date(2026, 10, 1)
KW = dict(commission=0.001, slippage_bps=3)


def us_day(d: date, path: dict[int, tuple[float, float, float, float]], base: float = 100.0) -> list[UsBar]:
    """09:30부터 15:59까지 1분봉(뉴욕 시간)."""
    out = []
    for m in range(390):
        at = datetime(d.year, d.month, d.day, 9, 30, tzinfo=ET) + timedelta(minutes=m)
        o, h, lo, c = path.get(m, (base, base + 0.05, base - 0.05, base))
        out.append(UsBar(at, o, h, lo, c))
    return out


def test_orb5_buys_after_up_first_five_minutes_and_flattens_at_1500():
    path = {0: (100.0, 100.1, 99.9, 100.0), 4: (100.2, 100.4, 100.1, 100.3),  # 첫 5분 양봉(100.0 → 100.3)
            5: (100.3, 100.4, 100.2, 100.3)}
    path.update({m: (101.0, 101.1, 100.9, 101.0) for m in range(6, 390)})
    res = run_us({D: us_day(D, path)}, RULE["orb5_first"], **KW)
    [r] = res.trades
    buy, sell = 100.3 * 1.0003, 101.0 * 0.9997  # 09:35 시가에 매수, 15:00 봉 시가에 매도(불리분 3bp)
    assert r == pytest.approx(sell * 0.999 / (buy * 1.001) - 1)
    assert res.metrics()["return_pct"] == pytest.approx(0.8 * r * 100, abs=0.01)


def test_orb5_skips_down_first_candle_and_stops_at_range_low():
    down = {0: (100.0, 100.1, 99.8, 100.0), 4: (99.9, 99.9, 99.7, 99.8)}
    assert run_us({D: us_day(D, down)}, RULE["orb5_first"], **KW).trades == []
    up_then_fall = {0: (100.0, 100.1, 99.9, 100.0), 4: (100.1, 100.3, 100.0, 100.2), 10: (99.8, 99.8, 99.5, 99.6)}
    [r] = run_us({D: us_day(D, up_then_fall)}, RULE["orb5_first"], **KW).trades
    assert r < -0.002  # 범위 최저가(99.9) 아래 손절


def test_volatility_breakout_uses_previous_day_range():
    d0, d1 = D, D + timedelta(days=1)
    days = {d0: us_day(d0, {0: (100.0, 102.0, 98.0, 100.0)}),  # 전날 변동폭 4.0
            d1: us_day(d1, {100: (101.0, 102.5, 101.0, 102.4)}, base=100.0)}
    res = run_us(days, RULE["vb"], start=d1, **KW)
    [r] = res.trades  # 목표 100 + 0.5×4 = 102 돌파 → 매수, 15:00 청산(100.0)이라 손실
    assert r < 0


def test_never_holds_past_1500_and_costs_hurt_baseline_on_flat_days():
    days = {D + timedelta(days=i): us_day(D + timedelta(days=i), {}) for i in range(5)}
    res = run_us(days, RULE["open_close"], **KW)
    assert len(res.trades) == 5 and all(r < 0 for r in res.trades)  # 평평한 날엔 비용만큼 손해


def test_csv_roundtrip_and_session_filter(tmp_path):
    rows = [(datetime(2026, 10, 1, 13, 29, tzinfo=ZoneInfo("UTC")), Decimal("1.5"), Decimal("2"), Decimal("1"),
             Decimal("1.75")),
            (datetime(2026, 10, 1, 13, 30, tzinfo=ZoneInfo("UTC")), Decimal("187.23"), Decimal("187.5"),
             Decimal("187.1"), Decimal("187.4"))]  # UTC 13:29 = 뉴욕 09:29(장 전), 13:30 = 09:30
    save_us_minutes(tmp_path / "x.csv", rows)
    bars = load_us_minutes(tmp_path / "x.csv")
    assert bars[1].close == 187.4 and bars[1].at.tzinfo is not None
    assert [b.close for b in us_days(bars)[date(2026, 10, 1)]] == [187.4]


def test_report(tmp_path):
    data = {}
    for sym, drift in (("SPY", 0.02), ("NVDA", 0.1)):
        bars = []
        d = D
        for i in range(40):
            while d.weekday() >= 5:
                d += timedelta(days=1)
            base = 100 + i * drift
            bars += us_day(d, {0: (base, base + 0.1, base - 0.1, base), 4: (base + 0.1, base + 0.3, base, base + 0.2)},
                           base=base + 0.2)
            d += timedelta(days=1)
        data[sym] = bars
    text = write_us_intraday_report(data, tmp_path, **KW).read_text(encoding="utf-8")
    for s in ("## SPY", "## NVDA", "5분 시가 범위", "변동성 돌파", "그냥 보유", "## 결론", "시장가 불리분 3bp"):
        assert s in text, s


async def test_fetch_us_minutes_keeps_decimals():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts.backfill import fetch_us_minutes

    from toss_trader.models import CandlePage

    page = CandlePage.model_validate({"candles": [{"time": "2026-10-01T13:30:00+00:00", "openPrice": "187.23",
                                                   "highPrice": "187.5", "lowPrice": "187.1", "closePrice": "187.4"}],
                                      "nextBefore": None})

    async def fetch(before):
        return page

    [row] = await fetch_us_minutes(fetch)
    assert row[1] == Decimal("187.23") and row[4] == Decimal("187.4")
