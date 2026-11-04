from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from toss_trader.broker import RateGroup, group_for
from toss_trader.config import RiskConfig
from toss_trader.intraday import MinuteBar
from toss_trader.kr_etf_rotation import (
    build_universe,
    is_domestic_equity,
    run_rotation,
    write_rotation_report,
)
from toss_trader.models import Price

KST = ZoneInfo("Asia/Seoul")
RISK = RiskConfig()
RATE = Decimal("0.00015")
START = date(2026, 9, 1)


def kday(d: date, base: int, *, vol5: int = 1000, up: bool = True, path: dict | None = None) -> list[MinuteBar]:
    """09:00~15:19 1분봉. 첫 5분 거래량 합 vol5, up이면 첫 5분 양봉(5원씩 오름)."""
    path = path or {}
    out = []
    for m in range(380):
        at = datetime(d.year, d.month, d.day, 9, 0, tzinfo=KST) + timedelta(minutes=m)
        if m < 5:
            o = base + (5 * m if up else -5 * m)
            c = o + (5 if up else -5)
            out.append(MinuteBar(at, o, max(o, c) + 5, min(o, c) - 5, c, vol5 // 5))
        else:
            o, h, lo, c = path.get(m, (base, base + 10, base - 10, base))
            out.append(MinuteBar(at, o, h, lo, c, 100))
    return out


def history(base: int, n: int = 15) -> tuple[list[MinuteBar], list[date]]:
    bars, d, ds = [], START, []
    while len(ds) < n:
        if d.weekday() < 5:
            bars += kday(d, base)
            ds.append(d)
        d += timedelta(days=1)
    return bars, ds


def next_day(ds: list[date]) -> date:
    t = ds[-1] + timedelta(days=1)
    while t.weekday() >= 5:
        t += timedelta(days=1)
    return t


def test_domestic_equity_filter():
    assert is_domestic_equity("KODEX 반도체") and is_domestic_equity("TIGER 2차전지TOP10")
    for name in ("KODEX 레버리지", "KODEX 200선물인버스2X", "TIGER 미국S&P500", "KODEX 국고채3년", "TIGER 골드선물",
                 "KODEX 200타겟위클리커버드콜", "TIGER CD금리투자KIS"):
        assert not is_domestic_equity(name), name


async def test_build_universe_ranks_by_traded_value():
    class Fake:
        async def get_sectors(self, market):
            return [{"sectorId": "10", "depth": 0}, {"sectorId": "100", "depth": 1}, {"sectorId": "103", "depth": 2}]

        async def get_sector_etfs(self, sid, market):
            return {"10": [{"symbol": "A", "name": "KODEX 반도체"}, {"symbol": "L", "name": "KODEX 레버리지"}],
                    "100": [{"symbol": "B", "name": "TIGER 2차전지"}, {"symbol": "A", "name": "KODEX 반도체"}],
                    "103": [{"symbol": "Z", "name": "소분류는 안 봄"}]}[sid]

        async def get_prices(self, syms):
            return [Price(symbol=s, price=10_000, tradedValue={"A": 5, "B": 9}[s]) for s in syms]

    assert await build_universe(Fake(), size=5) == [("B", "TIGER 2차전지"), ("A", "KODEX 반도체")]
    assert group_for("GET", "/api/v1/sectors/10/etfs") is RateGroup.SECTOR


def test_rotation_buys_hot_up_etf_with_integer_shares():
    a, ds = history(10_000)
    b, _ = history(20_000)
    t = next_day(ds)
    rise = {m: (10_100 + 5 * (m // 10), 10_120 + 5 * (m // 10), 10_100 + 5 * (m // 10), 10_110 + 5 * (m // 10))
            for m in range(5, 380)}  # 첫 5분 최고가(10,030) 돌파 후 꾸준히 상승
    a += kday(t, 10_000, vol5=5000, path=rise)
    b += kday(t, 20_000, vol5=5000, up=False)  # 거래 몰렸지만 음봉 → 안 삼
    res, traded = run_rotation({"A": a, "B": b}, RISK, commission_rate=RATE, start=t, end=t)
    assert traded == {"A": 1}
    [rt] = res.round_trips
    assert rt.entry_price == 10_100 + 5 and isinstance(rt.qty, int) and rt.qty == 26_666 // 10_105  # 80% ÷ 3칸
    assert rt.exit_reason == "A:FLAT_BY_CLOSE" and rt.pnl > 0
    free, _ = run_rotation({"A": a, "B": b}, RISK, commission_rate=RATE, frictionless=True, start=t, end=t)
    assert free.round_trips[0].pnl > rt.pnl  # 비용이 없으면 더 많이 남는다


def test_unaffordable_slot_is_skipped():
    a, ds = history(200_000)
    t = next_day(ds)
    a += kday(t, 200_000, vol5=5000, path={m: (200_500, 200_600, 200_500, 200_550) for m in range(5, 380)})
    res, traded = run_rotation({"A": a}, RISK, commission_rate=RATE, start=t, end=t)
    assert res.round_trips == [] and traded == {}  # 한 칸 약 2.7만원으로 20만원짜리는 못 삼


def test_report(tmp_path):
    data = {s: history(base, n=60)[0] for s, base in (("A", 10_000), ("B", 15_000), ("C", 8_000))}
    data["OLD"] = [MinuteBar(b.at, b.open, b.high, b.low, b.close) for b in data["A"]]  # 거래량 없음
    text = write_rotation_report(data, {"A": "KODEX 반도체"}, RISK, tmp_path, commission_rate=RATE).read_text(
        encoding="utf-8")
    for s in ("국내 ETF 여러 개", "KODEX 반도체(A)", "실제 비용", "비용 0", "그냥 보유", "거래량이 없어 제외: OLD", "## 결론"):
        assert s in text, s
    with pytest.raises(ValueError):
        write_rotation_report({"OLD": data["OLD"]}, {}, RISK, tmp_path, commission_rate=RATE)
