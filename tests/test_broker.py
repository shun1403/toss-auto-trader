import itertools
from datetime import datetime
from email.utils import formatdate
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from toss_trader.auth import TokenCache
from toss_trader.broker import (
    ApiError,
    ForbiddenError,
    RateGroup,
    RateLimiter,
    TokenBucket,
    TossClient,
    UnknownOutcomeError,
    group_for,
)
from toss_trader.models import Order, OrderStatus

KST = ZoneInfo("Asia/Seoul")


@pytest.fixture
async def env(tmp_path, clock, base_url):
    http = httpx.AsyncClient(base_url=base_url)
    cache = TokenCache(tmp_path / "token.json", "cid", "csecret", http, now=clock)
    forbidden: list[str] = []
    client = TossClient(
        http=http,
        token_cache=cache,
        account_seq=17,
        clock=clock,
        wall_clock=clock,
        sleep=clock.sleep,
        now_kst=lambda: datetime(2026, 11, 2, 10, 0, tzinfo=KST),
        on_forbidden=forbidden.append,
        jitter=lambda: 0.0,
    )
    yield client, forbidden
    await http.aclose()


@pytest.fixture
def token_route(base_url):
    issued = itertools.count(1)
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{base_url}/oauth2/token").mock(
            side_effect=lambda req: httpx.Response(
                200, json={"access_token": f"tok-{next(issued)}", "expires_in": 86400}
            )
        )
        yield mock


async def test_200_accounts_without_account_header(env, token_route, base_url):
    client, _ = env
    route = token_route.get(f"{base_url}/api/v1/accounts").mock(
        return_value=httpx.Response(200, json={"result": [{"accountSeq": 17, "accountType": "BROKERAGE"}]})
    )
    accounts = await client.get_accounts()
    assert accounts[0].account_seq == 17
    req = route.calls[0].request
    assert req.headers["authorization"] == "Bearer tok-1"
    assert "x-tossinvest-account" not in req.headers


async def test_account_scoped_endpoint_sends_account_header(env, token_route, base_url):
    client, _ = env
    route = token_route.get(f"{base_url}/api/v1/holdings").mock(
        return_value=httpx.Response(200, json={"result": [{"symbol": "496080", "quantity": "3"}]})
    )
    holdings = await client.get_holdings()
    assert holdings[0].symbol == "496080"
    assert route.calls[0].request.headers["x-tossinvest-account"] == "17"


async def test_401_invalid_token_refreshes_once(env, token_route, base_url):
    client, _ = env
    calls = []

    def handler(req):
        calls.append(req.headers["authorization"])
        if len(calls) == 1:
            return httpx.Response(401, json={"code": "invalid-token", "message": "expired"})
        return httpx.Response(200, json={"result": []})

    token_route.get(f"{base_url}/api/v1/accounts").mock(side_effect=handler)
    assert await client.get_accounts() == []
    assert calls == ["Bearer tok-1", "Bearer tok-2"]


async def test_401_twice_raises(env, token_route, base_url):
    client, _ = env
    route = token_route.get(f"{base_url}/api/v1/accounts").mock(
        return_value=httpx.Response(401, json={"code": "invalid-token", "message": "expired"})
    )
    with pytest.raises(ApiError) as exc:
        await client.get_accounts()
    assert exc.value.status == 401
    assert route.call_count == 2


async def test_403_no_retry_and_halts(env, token_route, base_url):
    client, forbidden = env
    route = token_route.get(f"{base_url}/api/v1/accounts").mock(
        return_value=httpx.Response(403, json={"code": "forbidden-ip", "message": "ip not allowed"})
    )
    with pytest.raises(ForbiddenError):
        await client.get_accounts()
    assert route.call_count == 1
    assert len(forbidden) == 1


async def test_429_waits_retry_after(env, token_route, base_url, clock):
    client, _ = env
    route = token_route.get(f"{base_url}/api/v1/accounts").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "2"}, json={"code": "too-many-requests"}),
            httpx.Response(200, json={"result": []}),
        ]
    )
    await client.get_accounts()
    assert route.call_count == 2
    assert 2.0 in clock.sleeps


async def test_5xx_retries_with_backoff_then_succeeds(env, token_route, base_url, clock):
    client, _ = env
    # holdings(ASSET 5/s)는 backoff 동안 버킷이 차므로 sleep에 rate limit 대기가 섞이지 않는다
    route = token_route.get(f"{base_url}/api/v1/holdings").mock(
        side_effect=[httpx.Response(502), httpx.Response(503), httpx.Response(200, json={"result": []})]
    )
    await client.get_holdings()
    assert route.call_count == 3
    assert clock.sleeps == [0.5, 1.0]


async def test_5xx_gives_up_after_three_retries(env, token_route, base_url):
    client, _ = env
    route = token_route.get(f"{base_url}/api/v1/accounts").mock(return_value=httpx.Response(500))
    with pytest.raises(ApiError) as exc:
        await client.get_accounts()
    assert route.call_count == 4
    assert exc.value.status == 500
    assert client.consecutive_errors == 1


async def test_timeout_retries_for_reads(env, token_route, base_url):
    client, _ = env
    route = token_route.get(f"{base_url}/api/v1/accounts").mock(
        side_effect=[httpx.ReadTimeout("t"), httpx.Response(200, json={"result": []})]
    )
    await client.get_accounts()
    assert route.call_count == 2


async def test_non_retryable_request_raises_unknown_outcome(env, token_route, base_url):
    client, _ = env
    route = token_route.post(f"{base_url}/api/v1/orders").mock(side_effect=httpx.ReadTimeout("t"))
    with pytest.raises(UnknownOutcomeError):
        await client.request("POST", "/api/v1/orders", json={"x": 1}, account=True, retry=False)
    assert route.call_count == 1


async def test_non_retryable_5xx_is_unknown_outcome(env, token_route, base_url):
    client, _ = env
    route = token_route.post(f"{base_url}/api/v1/orders").mock(return_value=httpx.Response(504))
    with pytest.raises(UnknownOutcomeError):
        await client.request("POST", "/api/v1/orders", json={"x": 1}, account=True, retry=False)
    assert route.call_count == 1


async def test_error_envelope_parsed(env, token_route, base_url):
    client, _ = env
    token_route.get(f"{base_url}/api/v1/prices").mock(
        return_value=httpx.Response(
            400,
            json={
                "error": {
                    "code": "invalid-request",
                    "message": "bad tick",
                    "requestId": "req-123",
                    "data": {"tickSize": 5},
                }
            },
        )
    )
    with pytest.raises(ApiError) as exc:
        await client.get_prices(["496080"])
    e = exc.value
    assert (e.status, e.code, e.request_id, e.data) == (400, "invalid-request", "req-123", {"tickSize": 5})


async def test_consecutive_errors_reset_on_success(env, token_route, base_url):
    client, _ = env
    token_route.get(f"{base_url}/api/v1/accounts").mock(
        side_effect=[httpx.Response(400, json={"code": "x"}), httpx.Response(200, json={"result": []})]
    )
    with pytest.raises(ApiError):
        await client.get_accounts()
    assert client.consecutive_errors == 1
    await client.get_accounts()
    assert client.consecutive_errors == 0


async def test_clock_skew_recorded_from_date_header(env, token_route, base_url, clock):
    client, _ = env
    server_time = clock() + 5
    token_route.get(f"{base_url}/api/v1/accounts").mock(
        return_value=httpx.Response(
            200, headers={"Date": formatdate(server_time, usegmt=True)}, json={"result": []}
        )
    )
    await client.get_accounts()
    assert client.clock_skew_sec == pytest.approx(5, abs=1)


async def test_clock_skew_compensates_for_whole_second_date_header(env, token_route, base_url, clock):
    """서버가 정확히 같은 시각이어도 Date 헤더는 초 단위로 잘린다 → 평균 0.5초 보정으로 오차가 1초 안쪽."""
    client, _ = env
    exact = clock()
    token_route.get(f"{base_url}/api/v1/accounts").mock(
        return_value=httpx.Response(200, headers={"Date": formatdate(int(exact), usegmt=True)}, json={"result": []})
    )
    await client.get_accounts()
    assert abs(client.clock_skew_sec) <= 1.0


def test_unknown_order_status_is_allowed():
    order = Order.model_validate({"orderId": "o1", "symbol": "496080", "status": "BRAND_NEW_STATE"})
    assert order.status == "BRAND_NEW_STATE"
    assert not OrderStatus.is_known(order.status)
    assert OrderStatus.is_known("PARTIAL_FILLED")


def test_order_execution_parsed():
    order = Order.model_validate(
        {
            "orderId": "o1",
            "symbol": "496080",
            "side": "BUY",
            "status": "FILLED",
            "quantity": "3",
            "price": "26105",
            "execution": {"filledQuantity": "3", "averageFilledPrice": "26105", "commission": "11", "tax": "0"},
        }
    )
    assert order.execution.filled_quantity == 3
    assert order.execution.commission == 11


@pytest.mark.parametrize(
    ("method", "path", "group"),
    [
        ("POST", "/oauth2/token", RateGroup.AUTH),
        ("GET", "/api/v1/accounts", RateGroup.ACCOUNT),
        ("GET", "/api/v1/holdings", RateGroup.ASSET),
        ("GET", "/api/v1/prices", RateGroup.MARKET_DATA),
        ("GET", "/api/v1/candles", RateGroup.MARKET_DATA_CHART),
        ("GET", "/api/v1/stocks/496080/warnings", RateGroup.STOCK),
        ("GET", "/api/v1/stocks/496080/investor-trading", RateGroup.STOCK_TRADING_TREND),
        ("GET", "/api/v1/market-indicators/prices", RateGroup.MARKET_INDICATOR),
        ("GET", "/api/v1/market-indicators/KOSPI/candles", RateGroup.MARKET_INDICATOR_CHART),
        ("GET", "/api/v1/market-indicators/KOSPI/investor-trading", RateGroup.MARKET_INDICATOR),
        ("GET", "/api/v1/exchange-rate", RateGroup.MARKET_INFO),
        ("GET", "/api/v1/market-calendar/KR", RateGroup.MARKET_INFO),
        ("POST", "/api/v1/orders", RateGroup.ORDER),
        ("POST", "/api/v1/orders/abc/cancel", RateGroup.ORDER),
        ("GET", "/api/v1/orders", RateGroup.ORDER_HISTORY),
        ("GET", "/api/v1/orders/abc", RateGroup.ORDER_HISTORY),
        ("GET", "/api/v1/buying-power", RateGroup.ORDER_INFO),
    ],
)
def test_group_mapping(method, path, group):
    assert group_for(method, path) is group


async def test_token_bucket_limits_rate(clock):
    bucket = TokenBucket(rate=lambda: 2, clock=clock, sleep=clock.sleep)
    start = clock()
    for _ in range(6):
        await bucket.acquire()
    # 처음 2개는 즉시, 나머지 4개는 0.5초 간격
    assert clock() - start == pytest.approx(2.0)


async def test_order_info_rate_drops_to_3_between_0900_and_0910(clock):
    now = {"t": datetime(2026, 11, 2, 9, 5, tzinfo=KST)}
    limiter = RateLimiter(clock=clock, sleep=clock.sleep, now_kst=lambda: now["t"])
    assert limiter.rate_of(RateGroup.ORDER_INFO) == 3
    now["t"] = datetime(2026, 11, 2, 9, 10, tzinfo=KST)
    assert limiter.rate_of(RateGroup.ORDER_INFO) == 6
    assert limiter.rate_of(RateGroup.ACCOUNT) == 1


# ---------------------------------------------------------------- spec/openapi.json 형식


async def test_spec_shapes_for_market_and_account_endpoints(env, token_route, base_url):
    from decimal import Decimal

    client, _ = env
    token_route.get(f"{base_url}/api/v1/stocks").mock(return_value=httpx.Response(200, json={"result": [{
        "symbol": "496080", "name": "TIGER 코리아밸류업", "securityType": "ETF", "status": "ACTIVE",
        "leverageFactor": "1", "koreanMarketDetail": {
            "liquidationTrading": False, "nxtSupported": True, "krxTradingSuspended": False, "nxtTradingSuspended": True}}]}))
    token_route.get(f"{base_url}/api/v1/commissions").mock(return_value=httpx.Response(200, json={"result": [
        {"marketCountry": "US", "commissionRate": "0.001"}, {"marketCountry": "KR", "commissionRate": "0.00015"}]}))
    bp = token_route.get(f"{base_url}/api/v1/buying-power").mock(return_value=httpx.Response(200, json={"result": {
        "currency": "KRW", "cashBuyingPower": "100000"}}))
    fx = token_route.get(f"{base_url}/api/v1/exchange-rate").mock(return_value=httpx.Response(200, json={"result": {
        "baseCurrency": "USD", "quoteCurrency": "KRW", "rate": "1385.5", "midRate": "1380"}}))
    token_route.get(f"{base_url}/api/v1/candles").mock(return_value=httpx.Response(200, json={"result": {
        "candles": [{"timestamp": "2026-10-30T00:00:00+09:00", "openPrice": "26000", "highPrice": "26200",
                     "lowPrice": "25900", "closePrice": "26105", "volume": "1000", "currency": "KRW"}],
        "nextBefore": None}}))

    stock = await client.get_stock("496080")
    assert stock.trading_suspended is True and stock.liquidation_trading is False  # NXT 정지도 정지로 본다
    assert stock.leverage_factor == Decimal("1")
    assert (await client.get_commissions()).commission_rate == Decimal("0.00015")  # KR 항목
    assert (await client.get_buying_power()).cash_buying_power == 100_000
    assert bp.calls[0].request.url.params["currency"] == "KRW"  # 필수 파라미터
    assert (await client.get_exchange_rate()).rate == Decimal("1385.5")
    assert dict(fx.calls[0].request.url.params) == {"baseCurrency": "USD", "quoteCurrency": "KRW"}
    page = await client.get_candles("496080", "1d")
    assert page.candles[0].close == Decimal("26105") and page.next_before is None


def test_unfilled_order_with_null_fees_validates():
    o = Order.model_validate({
        "orderId": "o1", "symbol": "496080", "side": "BUY", "orderType": "LIMIT", "timeInForce": "DAY",
        "status": "PENDING", "price": "26100", "quantity": "3", "currency": "KRW",
        "orderedAt": "2026-11-03T15:00:01.000+09:00", "execution": {
            "filledQuantity": "0", "averageFilledPrice": None, "filledAmount": None, "commission": None, "tax": None,
            "filledAt": None, "settlementDate": None}})
    assert o.execution.commission == 0 and o.execution.tax == 0 and o.execution.filled_quantity == 0


async def test_list_orders_follows_next_cursor(env, token_route, base_url):
    client, _ = env
    pages = {
        None: {"orders": [{"orderId": f"o{i}", "status": "FILLED"} for i in range(20)], "nextCursor": "c1"},
        "c1": {"orders": [{"orderId": f"o{i}", "status": "FILLED"} for i in range(20, 40)], "nextCursor": "c2"},
        "c2": {"orders": [{"orderId": "o40", "status": "CANCELED"}], "nextCursor": None},
    }
    route = token_route.get(f"{base_url}/api/v1/orders").mock(
        side_effect=lambda r: httpx.Response(200, json={"result": pages[r.url.params.get("cursor")]}))
    orders = await client.list_orders("CLOSED", **{"from": "2026-11-03"})
    assert [o.order_id for o in orders] == [f"o{i}" for i in range(41)]
    assert route.call_count == 3
    assert route.calls[1].request.url.params["from"] == "2026-11-03"


async def test_list_orders_stops_when_server_ignores_cursor(env, token_route, base_url):
    client, _ = env
    # 커서 파라미터를 무시하고 같은 첫 페이지를 계속 주는 서버 → 무한 반복하지 않는다
    route = token_route.get(f"{base_url}/api/v1/orders").mock(return_value=httpx.Response(200, json={"result": {
        "orders": [{"orderId": "o1", "status": "PENDING"}], "nextCursor": "same"}}))
    orders = await client.list_orders("OPEN")
    assert [o.order_id for o in orders] == ["o1"] and route.call_count == 2
