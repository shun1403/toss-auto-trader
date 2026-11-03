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
    # asyncapi.json 예시 형식: 종목코드·accountSeq는 topic 끝에만 있다
    trade = parse_ws_message({"type": "message", "topic": "trade:kr:496080", "data": {
        "price": "26105", "volume": "3", "timestamp": "2026-11-03T14:59:59.000+09:00", "currency": "KRW"}})
    assert trade.kind == "trade" and trade.symbol == "496080" and trade.price == 26_105
    assert trade.at.tzinfo is not None
    ob = parse_ws_message({"type": "message", "topic": "orderbook:kr:496080", "data": {
        "timestamp": "2026-11-03T14:59:59.000+09:00", "currency": "KRW",
        "asks": [{"price": "26110", "volume": "1"}], "bids": [{"price": "26105", "volume": "2"}]}})
    assert ob.kind == "orderbook" and ob.symbol == "496080" and ob.best_ask == 26_110 and ob.best_bid == 26_105
    order = parse_ws_message({"type": "message", "topic": "personal:order:17", "data": {
        "event": "FILL", "accountSeq": "17", "order": {"orderId": "o1", "status": "FILLED"}}})
    assert order.kind == "order" and order.payload == {"orderId": "o1", "status": "FILLED"}
    assert parse_ws_message({"type": "message", "topic": "weird:x:1", "data": {}}).kind == "unknown"
    assert parse_ws_message({"type": "subscriptions", "subscribed": [], "rejected": []}).kind == "unknown"


def test_ws_order_event_validates_as_order():
    from toss_trader.models import Order

    # 미체결 주문: execution.commission·tax가 null (filledAt 없음)
    ev = parse_ws_message({"type": "message", "topic": "personal:order:17", "data": {
        "event": "PENDING", "accountSeq": "17", "order": {
            "orderId": "o1", "symbol": "496080", "side": "BUY", "orderType": "LIMIT", "timeInForce": "DAY",
            "status": "PENDING", "price": "26100", "quantity": "3", "orderAmount": None, "currency": "KRW",
            "orderedAt": "2026-11-03T15:00:01.000+09:00", "canceledAt": None, "execution": {
                "filledQuantity": "0", "averageFilledPrice": None, "filledAmount": None, "commission": None,
                "tax": None, "settlementDate": None}}}})
    o = Order.model_validate(ev.payload)
    assert (o.order_id, o.quantity, o.price, o.execution.filled_quantity, o.execution.commission) == ("o1", 3, 26_100, 0, 0)


async def test_dispatcher_routes_and_survives_bad_messages(clock):
    import asyncio

    from toss_trader.market_data import dispatch_forever

    cache, _ = make_cache(clock)
    orders = []

    async def on_order(payload):
        orders.append(payload)

    q = asyncio.Queue()
    for m in [
        {"type": "message", "topic": "trade:kr:496080", "data": {"price": "oops"}},  # 잘못된 값
        {"type": "message", "topic": "trade:kr:496080", "data": {"price": "26105", "timestamp": clock().isoformat()}},
        {"type": "message", "topic": "personal:order:17", "data": {
            "event": "PENDING", "accountSeq": "17", "order": {"orderId": "o1", "status": "PENDING"}}},
    ]:
        q.put_nowait(m)
    task = asyncio.create_task(dispatch_forever(q, cache, on_order))
    await asyncio.wait_for(q.join(), 2)
    task.cancel()
    assert (await cache.get_quote("496080")).price == 26_105
    assert orders == [{"orderId": "o1", "status": "PENDING"}]


async def test_rest_quote_is_fresh_even_if_last_trade_was_minutes_ago(clock):
    """거래가 뜸해 마지막 체결이 3분 전이어도, 방금 REST로 받은 현재가는 지연이 아니다."""
    async def fetch(symbols):
        return [Price(symbol=s, price=26_100, timestamp=clock() - timedelta(minutes=3)) for s in symbols]

    cache = MarketDataCache(fetch_prices=fetch, max_age_sec=15, now=clock)
    q = await cache.get_quote("496080")
    assert (q.price, q.source, q.stale, q.at) == (26_100, "rest", False, clock())
    assert not cache.is_delayed("496080")


async def test_rest_quote_from_previous_day_is_stale(clock):
    async def fetch(symbols):
        return [Price(symbol=s, price=26_100, timestamp=clock() - timedelta(days=1)) for s in symbols]

    cache = MarketDataCache(fetch_prices=fetch, max_age_sec=15, now=clock)
    q = await cache.get_quote("496080")
    assert q.stale and cache.is_delayed("496080")
