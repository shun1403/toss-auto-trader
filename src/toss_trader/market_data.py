"""시세 캐시와 최신성 판단 (Task 5-4).

- WS 체결이 `max_age_sec`(15초) 안이면 그 값을 쓴다.
- 오래됐으면(체결이 뜸한 경우 포함) REST `prices`로 보완한다. REST 값은 받은 시각 기준으로 새 값이다.
  REST도 실패하거나 마지막 체결이 오늘이 아니면 `stale=True`("지연")로 돌려준다.
- 이벤트 시각이 현재 값보다 이른 체결·호가(역순 도착)는 무시한다.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from toss_trader.logsetup import get_logger
from toss_trader.models import Orderbook, Price, _krw

log = get_logger(__name__)
KST = ZoneInfo("Asia/Seoul")


@dataclass(frozen=True)
class Quote:
    symbol: str
    price: int | None
    at: datetime | None
    source: Literal["ws", "rest", "none"]
    stale: bool


@dataclass(frozen=True)
class TopOfBook:
    symbol: str
    best_ask: int | None
    best_bid: int | None
    at: datetime


@dataclass(frozen=True)
class WsEvent:
    kind: Literal["trade", "orderbook", "order", "unknown"]
    symbol: str | None = None
    price: int | None = None
    best_ask: int | None = None
    best_bid: int | None = None
    at: datetime | None = None
    payload: dict[str, Any] | None = None


def _parse_time(v: Any) -> datetime | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        ts = v / 1000 if v > 1e11 else v
        return datetime.fromtimestamp(ts, tz=KST)
    dt = datetime.fromisoformat(str(v))
    return dt if dt.tzinfo else dt.replace(tzinfo=KST)


def parse_ws_message(msg: dict[str, Any]) -> WsEvent:
    """`{"type":"message","topic":"trade:kr:496080","data":{...}}`. 종목코드(주문은 accountSeq)는 topic 끝에만 있다."""
    if msg.get("type") != "message":
        return WsEvent(kind="unknown", payload=msg)
    channel, _, code = str(msg.get("topic") or "").rpartition(":")
    data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
    if channel.startswith("trade:"):
        return WsEvent(kind="trade", symbol=code, price=_krw(data.get("price")), at=_parse_time(data.get("timestamp")))
    if channel.startswith("orderbook:"):
        ob = Orderbook.model_validate(data)
        return WsEvent(kind="orderbook", symbol=code, best_ask=ob.best_ask, best_bid=ob.best_bid,
                       at=_parse_time(data.get("timestamp")))
    if channel == "personal:order" and isinstance(data.get("order"), dict):
        return WsEvent(kind="order", payload=data["order"])  # REST 주문 상세와 같은 모양
    return WsEvent(kind="unknown", payload=msg)


class MarketDataCache:
    def __init__(
        self,
        *,
        fetch_prices: Callable[[list[str]], Awaitable[list[Price]]],
        max_age_sec: int = 15,
        now: Callable[[], datetime] = lambda: datetime.now(KST),
    ):
        self._fetch = fetch_prices
        self._max_age = max_age_sec
        self._now = now
        self._quotes: dict[str, Quote] = {}
        self._books: dict[str, TopOfBook] = {}
        self._delayed: set[str] = set()

    # ------------------------------------------------------------ WS 입력

    def on_trade(self, symbol: str, price: int, at: datetime | None) -> None:
        at = at or self._now()
        cur = self._quotes.get(symbol)
        if cur and cur.at and at < cur.at:
            return
        self._quotes[symbol] = Quote(symbol, price, at, "ws", False)
        self._delayed.discard(symbol)

    def on_orderbook(self, symbol: str, best_ask: int | None, best_bid: int | None, at: datetime | None) -> None:
        at = at or self._now()
        cur = self._books.get(symbol)
        if cur and at < cur.at:
            return
        self._books[symbol] = TopOfBook(symbol, best_ask, best_bid, at)

    def apply(self, event: WsEvent) -> None:
        if event.kind == "trade" and event.symbol and event.price is not None:
            self.on_trade(event.symbol, event.price, event.at)
        elif event.kind == "orderbook" and event.symbol:
            self.on_orderbook(event.symbol, event.best_ask, event.best_bid, event.at)

    # ------------------------------------------------------------ 조회

    def _fresh(self, q: Quote | None) -> bool:
        return bool(q and q.at and q.price is not None and (self._now() - q.at).total_seconds() <= self._max_age)

    async def get_quote(self, symbol: str) -> Quote:
        cur = self._quotes.get(symbol)
        if self._fresh(cur):
            return cur  # type: ignore[return-value]
        try:
            prices = await self._fetch([symbol])
            p = next(p for p in prices if p.symbol == symbol)
            # REST 응답은 지금 받은 값이다. p.timestamp는 '마지막 체결 시각'이라 거래가 뜸하면 몇 분 전일 수 있는데,
            # 그렇다고 시세가 지연된 것은 아니다. 단 마지막 체결이 오늘이 아니면(거래 없음·정지) 지연으로 본다.
            now = self._now()
            if p.price is not None and (p.timestamp is None or p.timestamp.astimezone(KST).date() == now.date()):
                q = Quote(symbol, p.price, now, "rest", False)
                self._quotes[symbol] = q
                self._delayed.discard(symbol)
                return q
        except Exception as e:
            log.warning("price_rest_fallback_failed", symbol=symbol, error=type(e).__name__)
        self._delayed.add(symbol)
        if cur is None:
            return Quote(symbol, None, None, "none", True)
        return Quote(symbol, cur.price, cur.at, cur.source, True)

    def orderbook(self, symbol: str) -> TopOfBook | None:
        return self._books.get(symbol)

    def is_delayed(self, symbol: str) -> bool:
        return symbol in self._delayed


async def dispatch_forever(
    queue: Any,
    cache: MarketDataCache,
    on_order: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> None:
    """WS 큐 소비자. 시세는 캐시에, 주문 이벤트는 `on_order`로 보낸다. 잘못된 메시지는 건너뛴다."""
    while True:
        msg = await queue.get()
        try:
            event = parse_ws_message(msg)
            if event.kind == "order" and on_order is not None and event.payload is not None:
                await on_order(event.payload)
            else:
                cache.apply(event)
        except Exception as e:
            log.warning("ws_message_dropped", error=f"{type(e).__name__}: {e}")
        finally:
            queue.task_done()
