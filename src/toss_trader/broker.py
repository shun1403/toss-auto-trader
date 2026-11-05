"""토스 Open API REST 클라이언트 (계획서 4.2, Task 2).

- 그룹별 토큰 버킷 rate limiter (ORDER_INFO는 09:00~09:10 KST에 3/s)
- 재시도: 429는 Retry-After, 5xx·타임아웃은 지수 백오프 + jitter, 최대 3회
- 주문 생성처럼 `retry=False`인 요청은 자동 재시도하지 않고, 결과를 모르면 `UnknownOutcomeError`
- 401 invalid-token은 토큰을 1회만 재발급하고 다시 요청
- 403은 재시도하지 않고 `on_forbidden` 콜백(HALT_ALL + 알림) 후 `ForbiddenError`
- 서버 `Date` 헤더로 시계 오차를 기록한다(7.3 fail closed 입력)
"""

from __future__ import annotations

import asyncio
import random
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, time as dtime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from pydantic import TypeAdapter

from toss_trader.auth import TokenCache
from toss_trader.logsetup import get_logger
from toss_trader.models import (
    Account,
    BuyingPower,
    CandlePage,
    Candle,
    Commission,
    ExchangeRate,
    Holding,
    MarketDay,
    Order,
    Orderbook,
    Price,
    PriceLimits,
    SellableQuantity,
    StockInfo,
    StockWarning,
)

log = get_logger(__name__)
KST = ZoneInfo("Asia/Seoul")

MAX_RETRIES = 3
ORDER_CURSOR_PARAM = "cursor"  # GET /orders 다음 페이지 요청 파라미터 (응답의 nextCursor 값을 넘긴다)
ORDER_PAGES_MAX = 50
ORDER_PAGE_SIZE = 100  # CLOSED 페이지 크기 최대값
BACKOFF_BASE_SEC = 0.5
MAX_RETRY_AFTER_SEC = 30.0


class RateGroup(StrEnum):
    AUTH = "AUTH"
    ACCOUNT = "ACCOUNT"
    ASSET = "ASSET"
    MARKET_DATA = "MARKET_DATA"
    MARKET_DATA_CHART = "MARKET_DATA_CHART"
    STOCK = "STOCK"
    STOCK_TRADING_TREND = "STOCK_TRADING_TREND"
    MARKET_INDICATOR = "MARKET_INDICATOR"
    MARKET_INDICATOR_CHART = "MARKET_INDICATOR_CHART"
    MARKET_INFO = "MARKET_INFO"
    ORDER = "ORDER"
    ORDER_HISTORY = "ORDER_HISTORY"
    ORDER_INFO = "ORDER_INFO"
    SECTOR = "SECTOR"


# 초당 요청 수 (4.2절). 한도는 예고 없이 바뀔 수 있어 여유 없이 표기값 그대로 둔다.
RATE_LIMITS: dict[RateGroup, float] = {
    RateGroup.AUTH: 5,
    RateGroup.ACCOUNT: 1,
    RateGroup.ASSET: 5,
    RateGroup.MARKET_DATA: 15,
    RateGroup.MARKET_DATA_CHART: 20,
    RateGroup.STOCK: 5,
    RateGroup.STOCK_TRADING_TREND: 10,
    RateGroup.MARKET_INDICATOR: 10,
    RateGroup.MARKET_INDICATOR_CHART: 5,
    RateGroup.MARKET_INFO: 3,
    RateGroup.ORDER: 10,
    RateGroup.ORDER_HISTORY: 5,
    RateGroup.ORDER_INFO: 6,
    RateGroup.SECTOR: 2,  # 명세에 수치 없음 → 보수적으로
}
ORDER_INFO_OPENING_RATE = 3
ORDER_INFO_OPENING_WINDOW = (dtime(9, 0), dtime(9, 10))

_ROUTES: list[tuple[str, re.Pattern[str], RateGroup]] = [
    ("POST", re.compile(r"^/oauth2/token$"), RateGroup.AUTH),
    ("GET", re.compile(r"^/api/v1/accounts$"), RateGroup.ACCOUNT),
    ("GET", re.compile(r"^/api/v1/holdings$"), RateGroup.ASSET),
    ("GET", re.compile(r"^/api/v1/(prices|orderbook|trades|price-limits)$"), RateGroup.MARKET_DATA),
    ("GET", re.compile(r"^/api/v1/candles$"), RateGroup.MARKET_DATA_CHART),
    ("GET", re.compile(r"^/api/v1/stocks/[^/]+/(investor-trading|program-trades)$"), RateGroup.STOCK_TRADING_TREND),
    ("GET", re.compile(r"^/api/v1/stocks(/[^/]+(/warnings)?)?$"), RateGroup.STOCK),
    ("GET", re.compile(r"^/api/v1/market-indicators/[^/]+/candles$"), RateGroup.MARKET_INDICATOR_CHART),
    ("GET", re.compile(r"^/api/v1/market-indicators/"), RateGroup.MARKET_INDICATOR),
    ("GET", re.compile(r"^/api/v1/(exchange-rate|market-calendar/.+)$"), RateGroup.MARKET_INFO),
    ("POST", re.compile(r"^/api/v1/orders(/[^/]+/(modify|cancel))?$"), RateGroup.ORDER),
    ("GET", re.compile(r"^/api/v1/orders(/[^/]+)?$"), RateGroup.ORDER_HISTORY),
    ("GET", re.compile(r"^/api/v1/(buying-power|sellable-quantity|commissions)$"), RateGroup.ORDER_INFO),
    ("GET", re.compile(r"^/api/v1/sectors"), RateGroup.SECTOR),
]


def group_for(method: str, path: str) -> RateGroup:
    for m, pattern, group in _ROUTES:
        if m == method.upper() and pattern.search(path):
            return group
    raise ValueError(f"rate limit 그룹을 모르는 엔드포인트: {method} {path}")


# ---------------------------------------------------------------- errors


class ApiError(RuntimeError):
    def __init__(
        self,
        status: int,
        code: str | None = None,
        message: str | None = None,
        request_id: str | None = None,
        data: Any = None,
    ):
        self.status = status
        self.code = code
        self.message = message
        self.request_id = request_id
        self.data = data
        super().__init__(f"HTTP {status} {code or ''} {message or ''} (requestId={request_id})".strip())


class ForbiddenError(ApiError):
    """403: 허용 IP 미등록 등. 재시도 금지, 전체 중지."""


class UnknownOutcomeError(RuntimeError):
    """재시도하지 않는 요청(주문 생성)이 타임아웃·5xx로 끝나 접수 여부를 모름 → 9.3 절차."""

    def __init__(self, reason: str, status: int | None = None, request_id: str | None = None):
        self.reason = reason
        self.status = status
        self.request_id = request_id
        super().__init__(f"결과 불명: {reason} (status={status}, requestId={request_id})")


def parse_error(resp: httpx.Response) -> ApiError:
    code = message = request_id = None
    data: Any = None
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        err = body["error"] if isinstance(body.get("error"), dict) else body
        code = err.get("code") or (body.get("error") if isinstance(body.get("error"), str) else None)
        message = err.get("message")
        request_id = err.get("requestId") or body.get("requestId")
        data = err.get("data")
    request_id = request_id or resp.headers.get("X-Request-Id") or resp.headers.get("X-Tossinvest-Request-Id")
    cls = ForbiddenError if resp.status_code == 403 else ApiError
    return cls(resp.status_code, code, message, request_id, data)


# ---------------------------------------------------------------- rate limiter


class TokenBucket:
    def __init__(
        self,
        rate: Callable[[], float],
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self._rate = rate
        self._clock = clock
        self._sleep = sleep
        self._tokens = float(rate())
        self._last = clock()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                rate = float(self._rate())
                now = self._clock()
                self._tokens = min(rate, self._tokens + (now - self._last) * rate)
                self._last = now
                if self._tokens >= 1:
                    self._tokens -= 1
                    return
                await self._sleep((1 - self._tokens) / rate)


class RateLimiter:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        now_kst: Callable[[], datetime] = lambda: datetime.now(KST),
        limits: dict[RateGroup, float] | None = None,
    ):
        self._limits = dict(limits or RATE_LIMITS)
        self._now_kst = now_kst
        self._buckets = {
            g: TokenBucket(lambda g=g: self.rate_of(g), clock=clock, sleep=sleep) for g in self._limits
        }

    def rate_of(self, group: RateGroup) -> float:
        if group is RateGroup.ORDER_INFO:
            t = self._now_kst().astimezone(KST).time()
            start, end = ORDER_INFO_OPENING_WINDOW
            if start <= t < end:
                return min(self._limits[group], ORDER_INFO_OPENING_RATE)
        return self._limits[group]

    async def acquire(self, group: RateGroup) -> None:
        await self._buckets[group].acquire()


# ---------------------------------------------------------------- client


def _unwrap(body: Any) -> Any:
    """성공 응답 envelope 해제. `{"result": ...}` 또는 `{"data": ...}` 형태를 허용한다."""
    if isinstance(body, dict):
        for key in ("result", "data"):
            if key in body:
                return body[key]
    return body


def _as_list(value: Any, *keys: str) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for k in keys:
            if isinstance(value.get(k), list):
                return value[k]
    return [] if value is None else [value]


ForbiddenHook = Callable[[str], Any]


class TossClient:
    def __init__(
        self,
        *,
        http: httpx.AsyncClient,
        token_cache: TokenCache,
        account_seq: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        now_kst: Callable[[], datetime] = lambda: datetime.now(KST),
        on_forbidden: ForbiddenHook | None = None,
        jitter: Callable[[], float] = lambda: random.uniform(0, 0.25),
    ):
        self._http = http
        self._tokens = token_cache
        self.account_seq = account_seq
        self._wall = wall_clock
        self._sleep = sleep
        self._on_forbidden = on_forbidden
        self._jitter = jitter
        self.limiter = RateLimiter(clock=clock, sleep=sleep, now_kst=now_kst)
        self.consecutive_errors = 0
        self.clock_skew_sec: float | None = None
        self.last_request_id: str | None = None

    # ------------------------------------------------------------ core

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        account: bool = False,
        retry: bool = True,
    ) -> Any:
        try:
            result = await self._request(method, path, params=params, json=json, account=account, retry=retry)
        except (ApiError, UnknownOutcomeError, httpx.HTTPError):
            self.consecutive_errors += 1
            raise
        self.consecutive_errors = 0
        return result

    async def _request(
        self, method: str, path: str, *, params: Any, json: Any, account: bool, retry: bool
    ) -> Any:
        group = group_for(method, path)
        if account and self.account_seq is None:
            raise RuntimeError("accountSeq가 설정되지 않음")
        token = await self._tokens.get_token()
        refreshed = False
        attempt = 0
        while True:
            await self.limiter.acquire(group)
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            if account:
                headers["X-Tossinvest-Account"] = str(self.account_seq)
            sent_at = self._wall()
            try:
                resp = await self._http.request(method, path, params=_clean(params), json=json, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                if not retry:
                    log.error("request_outcome_unknown", method=method, path=path, error=type(e).__name__)
                    raise UnknownOutcomeError(type(e).__name__) from e
                if attempt >= MAX_RETRIES:
                    log.error("request_failed", method=method, path=path, error=type(e).__name__)
                    raise
                attempt += 1
                await self._sleep(self._backoff(attempt))
                continue

            self._record_meta(resp, sent_at)
            status = resp.status_code
            if 200 <= status < 300:
                return _unwrap(resp.json()) if resp.content else None

            err = parse_error(resp)
            log.warning(
                "api_error", method=method, path=path, status=status, code=err.code, request_id=err.request_id
            )
            if status == 401 and not refreshed:
                refreshed = True
                token = await self._tokens.refresh_after_401(token)
                continue
            if status == 403:
                await self._forbidden(f"{method} {path}: {err.code}")
                raise err
            if status == 429 and retry and attempt < MAX_RETRIES:
                attempt += 1
                await self._sleep(_retry_after(resp, self._backoff(attempt)))
                continue
            if status >= 500:
                if not retry:
                    raise UnknownOutcomeError(f"HTTP {status}", status=status, request_id=err.request_id)
                if attempt < MAX_RETRIES:
                    attempt += 1
                    await self._sleep(self._backoff(attempt))
                    continue
            raise err

    def _backoff(self, attempt: int) -> float:
        return BACKOFF_BASE_SEC * (2 ** (attempt - 1)) + self._jitter()

    def _record_meta(self, resp: httpx.Response, sent_at: float | None = None) -> None:
        self.last_request_id = resp.headers.get("X-Request-Id") or self.last_request_id
        date_header = resp.headers.get("Date")
        if date_header:
            try:
                server = parsedate_to_datetime(date_header).timestamp()
            except (TypeError, ValueError):
                return
            # Date 헤더는 초 단위로 잘려 있어 평균 0.5초 이르다. 서버가 응답을 만든 시각은 요청~응답 사이이므로
            # 그 중간 시각과 비교한다(네트워크 왕복 시간만큼 생기던 오차 제거).
            received = self._wall()
            local = (sent_at + received) / 2 if sent_at is not None else received
            self.clock_skew_sec = server + 0.5 - local

    async def _forbidden(self, reason: str) -> None:
        log.error("api_forbidden_halt", reason=reason)
        if self._on_forbidden is None:
            return
        result = self._on_forbidden(reason)
        if asyncio.iscoroutine(result):
            await result

    # ------------------------------------------------------------ 계좌·자산

    async def get_accounts(self) -> list[Account]:
        data = await self.request("GET", "/api/v1/accounts")
        return TypeAdapter(list[Account]).validate_python(_as_list(data, "accounts", "items"))

    async def get_holdings(self) -> list[Holding]:
        data = await self.request("GET", "/api/v1/holdings", account=True)
        return TypeAdapter(list[Holding]).validate_python(_as_list(data, "holdings", "items"))

    async def get_buying_power(self) -> BuyingPower:
        data = await self.request("GET", "/api/v1/buying-power", params={"currency": "KRW"}, account=True)
        return BuyingPower.model_validate(data)

    async def get_sellable_quantity(self, symbol: str) -> SellableQuantity:
        data = await self.request("GET", "/api/v1/sellable-quantity", params={"symbol": symbol}, account=True)
        return SellableQuantity.model_validate(data)

    async def get_commissions(self) -> Commission:
        """국내 주식 수수료율. 응답은 시장별 목록 [{marketCountry, commissionRate, ...}]."""
        data = await self.request("GET", "/api/v1/commissions", account=True)
        kr = next((c for c in _as_list(data) if isinstance(c, dict) and c.get("marketCountry") == "KR"), None)
        if kr is None:
            raise ApiError(404, "not-found", "국내(KR) 수수료 정보 없음")
        return Commission.model_validate(kr)

    # ------------------------------------------------------------ 시세

    async def get_prices(self, symbols: list[str]) -> list[Price]:
        data = await self.request("GET", "/api/v1/prices", params={"symbols": ",".join(symbols)})
        return TypeAdapter(list[Price]).validate_python(_as_list(data, "prices", "items"))

    async def get_sectors(self, market: str = "KR") -> list[dict[str, Any]]:
        """토스증권 섹터 분류(depth 0 대분류, 1 중분류, 2 소분류)."""
        return _as_list(await self.request("GET", "/api/v1/sectors", params={"marketCountry": market}), "sectors")

    async def get_sector_etfs(self, sector_id: str, market: str = "KR") -> list[dict[str, Any]]:
        """섹터 관련 ETF(직전 분기 시가총액 큰 순). 심볼·이름만."""
        data = await self.request("GET", f"/api/v1/sectors/{sector_id}/etfs", params={"marketCountry": market})
        return _as_list(data, "etfs")

    async def get_orderbook(self, symbol: str) -> Orderbook:
        return Orderbook.model_validate(await self.request("GET", "/api/v1/orderbook", params={"symbol": symbol}))

    async def get_trades(self, symbol: str) -> list[dict[str, Any]]:
        return _as_list(await self.request("GET", "/api/v1/trades", params={"symbol": symbol}), "trades", "items")

    async def get_price_limits(self, symbol: str) -> PriceLimits:
        data = await self.request("GET", "/api/v1/price-limits", params={"symbol": symbol})
        return PriceLimits.model_validate(data)

    async def get_candles(
        self,
        symbol: str,
        interval: str = "1d",
        *,
        count: int = 200,
        before: str | None = None,
        adjusted: bool = True,
    ) -> CandlePage:
        params = {"symbol": symbol, "interval": interval, "count": min(count, 200), "before": before,
                  "adjusted": str(adjusted).lower()}
        return _candle_page(await self.request("GET", "/api/v1/candles", params=params))

    async def get_stock(self, symbol: str) -> StockInfo:
        data = await self.request("GET", "/api/v1/stocks", params={"symbols": symbol})
        items = _as_list(data, "stocks", "items")
        if not items:
            raise ApiError(404, "not-found", f"종목 정보 없음: {symbol}")
        return StockInfo.model_validate(items[0])

    async def get_warnings(self, symbol: str) -> list[StockWarning]:
        data = await self.request("GET", f"/api/v1/stocks/{symbol}/warnings")
        return TypeAdapter(list[StockWarning]).validate_python(_as_list(data, "warnings", "items"))

    async def get_stock_investor_trading(self, symbol: str, **params: Any) -> Any:
        return await self.request("GET", f"/api/v1/stocks/{symbol}/investor-trading", params=params)

    async def get_program_trades(self, symbol: str, **params: Any) -> Any:
        return await self.request("GET", f"/api/v1/stocks/{symbol}/program-trades", params=params)

    # ------------------------------------------------------------ 시장 지표·정보

    async def get_market_indicator_prices(self, symbols: list[str]) -> Any:
        return await self.request(
            "GET", "/api/v1/market-indicators/prices", params={"symbols": ",".join(symbols)}
        )

    async def get_market_indicator_candles(
        self, symbol: str, interval: str = "1d", *, count: int = 200, before: str | None = None
    ) -> CandlePage:
        data = await self.request(
            "GET",
            f"/api/v1/market-indicators/{symbol}/candles",
            params={"interval": interval, "count": min(count, 200), "before": before},
        )
        return _candle_page(data)

    async def get_market_investor_trading(self, symbol: str = "KOSPI", **params: Any) -> Any:
        return await self.request("GET", f"/api/v1/market-indicators/{symbol}/investor-trading", params=params)

    async def get_exchange_rate(self, base: str = "USD", quote: str = "KRW") -> ExchangeRate:
        data = await self.request("GET", "/api/v1/exchange-rate", params={"baseCurrency": base, "quoteCurrency": quote})
        return ExchangeRate.model_validate(data)

    async def get_market_calendar(self, market: str = "KR", **params: Any) -> list[MarketDay]:
        """전일·당일·익일 영업일 3일치 ({previousBusinessDay, today, nextBusinessDay})."""
        data = await self.request("GET", f"/api/v1/market-calendar/{market}", params=params)
        return [MarketDay.from_kr_day(data[k]) for k in ("previousBusinessDay", "today", "nextBusinessDay")
                if (data or {}).get(k)]

    # ------------------------------------------------------------ 주문 조회 (생성·취소는 Task 12)

    async def list_orders(self, status: str = "OPEN", **params: Any) -> list[Order]:
        """주문 목록. `nextCursor`가 없을 때까지 모두 읽는다(명세 1.2.28: CLOSED만 `cursor`·`limit`(최대 100) 적용,
        OPEN은 전량 반환).

        서버가 커서 파라미터를 무시해 같은 페이지를 다시 주는 경우(파라미터 이름 불일치 등)를 감지해
        무한 반복하지 않고 경고를 남긴다.
        """
        orders: dict[str, Order] = {}
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(ORDER_PAGES_MAX):
            query = {"status": status, **({"limit": ORDER_PAGE_SIZE} if status == "CLOSED" else {}), **params}
            if cursor:
                query[ORDER_CURSOR_PARAM] = cursor
            data = await self.request("GET", "/api/v1/orders", params=query, account=True)
            page = TypeAdapter(list[Order]).validate_python(_as_list(data, "orders", "items", "records"))
            new = [o for o in page if o.order_id not in orders]
            for o in page:
                orders[o.order_id] = o
            nxt = data.get("nextCursor") if isinstance(data, dict) else None
            if not nxt:
                break
            if nxt in seen_cursors or (page and not new):
                log.warning("orders_pagination_stuck", status=status, pages=len(seen_cursors) + 1)
                break
            seen_cursors.add(nxt)
            cursor = nxt
        else:
            log.warning("orders_pagination_limit", status=status, pages=ORDER_PAGES_MAX)
        return list(orders.values())

    async def get_order(self, order_id: str) -> Order:
        return Order.model_validate(await self.request("GET", f"/api/v1/orders/{order_id}", account=True))


def _candle_page(data: Any) -> CandlePage:
    if isinstance(data, list):
        return CandlePage(candles=TypeAdapter(list[Candle]).validate_python(data))
    return CandlePage.model_validate(data or {})


def _clean(params: dict[str, Any] | None) -> dict[str, Any] | None:
    if params is None:
        return None
    return {k: v for k, v in params.items() if v is not None}


def _retry_after(resp: httpx.Response, default: float) -> float:
    raw = resp.headers.get("Retry-After")
    if raw is None:
        return default
    try:
        return min(max(float(raw), 0.0), MAX_RETRY_AFTER_SEC)
    except ValueError:
        try:
            delta = parsedate_to_datetime(raw).timestamp() - time.time()
            return min(max(delta, 0.0), MAX_RETRY_AFTER_SEC)
        except (TypeError, ValueError):
            return default
