from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from toss_trader.market_data import MarketDataCache, Quote, parse_ws_message
from toss_trader.models import Price

KST = ZoneInfo("Asia/Seoul")
T0 = datetime(2026, 11, 3, 14, 59, 50, tzinfo=KST)


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


def make_cache(clock, rest_prices=None, fail=False):
    calls = []

    async def fetch(symbols):
        calls.append(symbols)
        if fail:
            raise RuntimeError("REST down")
        return [Price(symbol=s, price=rest_prices[s], timestamp=clock()) for s in symbols]

    return MarketDataCache(fetch_prices=fetch, max_age_sec=15, now=clock), calls


async def test_fresh_ws_quote_is_used(clock):
    cache, calls = make_cache(clock)
    cache.on_trade("496080", 26_105, clock())
    clock.t += timedelta(seconds=10)
    q = await cache.get_quote("496080")
    assert (q.price, q.source, q.stale) == (26_105, "ws", False)
    assert calls == []


async def test_out_of_order_trade_is_ignored(clock):
    cache, _ = make_cache(clock)
    cache.on_trade("496080", 26_110, clock())
    cache.on_trade("496080", 26_000, clock() - timedelta(seconds=1))  # 늦게 도착한 과거 체결
    q = await cache.get_quote("496080")
    assert q.price == 26_110


async def test_stale_ws_falls_back_to_rest(clock):
    cache, calls = make_cache(clock, rest_prices={"496080": 26_120})
    cache.on_trade("496080", 26_105, clock())
    clock.t += timedelta(seconds=16)
    q = await cache.get_quote("496080")
    assert (q.price, q.source, q.stale) == (26_120, "rest", False)
    assert calls == [["496080"]]


async def test_rest_failure_marks_stale(clock):
    cache, _ = make_cache(clock, fail=True)
    cache.on_trade("496080", 26_105, clock())
    clock.t += timedelta(seconds=20)
    q = await cache.get_quote("496080")
    assert q.stale is True
    assert q.price == 26_105  # 마지막 값은 참고용으로만
    assert cache.is_delayed("496080")


async def test_no_data_at_all_returns_stale_none(clock):
    cache, _ = make_cache(clock, fail=True)
    q = await cache.get_quote("496080")
    assert q == Quote(symbol="496080", price=None, at=None, source="none", stale=True)


async def test_orderbook_updates_and_ignores_older(clock):
    cache, _ = make_cache(clock)
    cache.on_orderbook("496080", best_ask=26_110, best_bid=26_105, at=clock())
    cache.on_orderbook("496080", best_ask=26_200, best_bid=26_000, at=clock() - timedelta(seconds=2))
    ob = cache.orderbook("496080")
    assert (ob.best_ask, ob.best_bid) == (26_110, 26_105)


def test_parse_ws_message_routes_channels():
    trade = parse_ws_message({"channel": "trade:kr", "data": {"symbol": "496080", "price": "26105",
                                                             "tradedAt": "2026-11-03T14:59:59+09:00"}})
    assert trade.kind == "trade" and trade.symbol == "496080" and trade.price == 26_105
    assert trade.at.tzinfo is not None
    ob = parse_ws_message({"channel": "orderbook:kr", "data": {"symbol": "496080",
                                                              "asks": [{"price": 26110, "quantity": 1}],
                                                              "bids": [{"price": 26105, "quantity": 2}]}})
    assert ob.kind == "orderbook" and ob.best_ask == 26_110 and ob.best_bid == 26_105
    order = parse_ws_message({"channel": "personal:order", "data": {"orderId": "o1", "status": "FILLED"}})
    assert order.kind == "order" and order.payload["orderId"] == "o1"
    assert parse_ws_message({"channel": "weird"}).kind == "unknown"


async def test_dispatcher_routes_and_survives_bad_messages(clock):
    import asyncio

    from toss_trader.market_data import dispatch_forever

    cache, _ = make_cache(clock)
    orders = []

    async def on_order(payload):
        orders.append(payload)

    q = asyncio.Queue()
    for m in [
        {"channel": "trade:kr", "data": {"symbol": "496080", "price": "oops"}},  # 잘못된 값
        {"channel": "trade:kr", "data": {"symbol": "496080", "price": 26105, "tradedAt": clock().isoformat()}},
        {"channel": "personal:order", "data": {"orderId": "o1", "status": "PENDING"}},
    ]:
        q.put_nowait(m)
    task = asyncio.create_task(dispatch_forever(q, cache, on_order))
    await asyncio.wait_for(q.join(), 2)
    task.cancel()
    assert (await cache.get_quote("496080")).price == 26_105
    assert orders == [{"orderId": "o1", "status": "PENDING"}]
