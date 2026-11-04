from datetime import date, datetime, timedelta

import pytest

from toss_trader.stocks_in_play import picks_for, daily_stats, run_sip, write_sip_report
from toss_trader.us_intraday import ET, UsBar, load_us_minutes, save_us_minutes, us_days

START = date(2026, 9, 1)


def day(d: date, base: float, *, vol5: float = 1000, up: bool = True, path: dict | None = None) -> list[UsBar]:
    """09:30~15:59 1분봉. 첫 5분 거래량 합 = vol5, up이면 첫 5분 양봉."""
    path = path or {}
    out = []
    for m in range(390):
        at = datetime(d.year, d.month, d.day, 9, 30, tzinfo=ET) + timedelta(minutes=m)
        if m < 5:
            o = base + (0.1 * m if up else -0.1 * m)
            c = o + (0.1 if up else -0.1)
            bar = (o, max(o, c) + 0.05, min(o, c) - 0.05, c, vol5 / 5)
        else:
            bar = path.get(m, (base, base + 0.05, base - 0.05, base, 100))
        out.append(UsBar(at, *bar))
    return out


def history(base: float, n: int = 15) -> tuple[list[UsBar], list[date]]:
    bars, d, ds = [], START, []
    while len(ds) < n:
        if d.weekday() < 5:
            bars += day(d, base)
            ds.append(d)
        d += timedelta(days=1)
    return bars, ds


def test_picks_hot_up_stock_and_buys_breakout():
    a, ds = history(100.0)
    b, _ = history(50.0)
    c, _ = history(20.0)
    t = ds[-1] + timedelta(days=1)
    while t.weekday() >= 5:
        t += timedelta(days=1)
    # 첫 5분 최고가(100.55) 돌파 후 꾸준히 상승(손절선 = 매수가 − ATR 약 0.6의 10% 아래로는 안 내려감)
    rise = {m: (101 + 0.01 * m, 101.05 + 0.01 * m, 101 + 0.01 * m, 101.01 + 0.01 * m, 100) for m in range(5, 390)}
    a += day(t, 100.0, vol5=5000, path=rise)  # 거래량 5배, 양봉 → 매수
    b += day(t, 50.0, vol5=5000, up=False)    # 거래량 5배지만 음봉 → 매수 안 함
    c += day(t, 20.0, vol5=500)               # 거래량 평소 이하 → 후보 아님
    data = {"A": a, "B": b, "C": c}
    days = {s: us_days(x) for s, x in data.items()}
    stats = {s: daily_stats(x) for s, x in days.items()}
    picks = picks_for(t, days, stats)
    assert [p.symbol for p in picks] == ["A", "B"] and picks[0].up and not picks[1].up
    res, traded = run_sip(data, commission=0.001, slippage_bps=5, start=t, end=t)
    assert traded == {"A": 1} and len(res.trades) == 1 and res.trades[0] > 0
    assert res.metrics()["return_pct"] == pytest.approx(0.8 / 5 * res.trades[0] * 100, abs=0.01)


def test_stop_at_tenth_of_atr():
    a, ds = history(100.0)
    t = ds[-1] + timedelta(days=3)
    while t.weekday() >= 5:
        t += timedelta(days=1)
    path = {5: (100.6, 100.7, 100.5, 100.6, 100), 6: (100.5, 100.5, 99.0, 99.2, 100)}  # 돌파 직후 급락
    a += day(t, 100.0, vol5=5000, path=path)
    res, _ = run_sip({"A": a}, commission=0.001, slippage_bps=5, start=t, end=t)
    [r] = res.trades
    assert -0.01 < r < 0  # ATR(약 0.1~0.6)의 10%만큼 아래에서 손절 → 작은 손실


def test_volume_roundtrip_and_old_files(tmp_path):
    from decimal import Decimal

    at = datetime(2026, 10, 1, 9, 30, tzinfo=ET)
    save_us_minutes(tmp_path / "v.csv", [(at, Decimal("1"), Decimal("2"), Decimal("1"), Decimal("2"), Decimal("1234"))])
    assert load_us_minutes(tmp_path / "v.csv")[0].volume == 1234
    (tmp_path / "old.csv").write_text("datetime,open,high,low,close\n" + at.isoformat() + ",1,2,1,2\n", encoding="utf-8")
    assert load_us_minutes(tmp_path / "old.csv")[0].volume == 0


def test_report_and_missing_volume(tmp_path):
    data = {}
    for i, s in enumerate(("A", "B", "C")):
        bars, ds = history(30.0 + i * 10, n=60)
        data[s] = bars
    data["OLD"] = [UsBar(b.at, b.open, b.high, b.low, b.close, 0.0) for b in data["A"]]
    text = write_sip_report(data, tmp_path, commission=0.001, slippage_bps=5).read_text(encoding="utf-8")
    for s in ("Stocks in Play", "실제 비용", "비용 0", "그냥 보유", "거래량 없어 제외: OLD", "## 결론"):
        assert s in text, s
    with pytest.raises(ValueError):
        write_sip_report({"OLD": data["OLD"]}, tmp_path, commission=0.001, slippage_bps=5)
