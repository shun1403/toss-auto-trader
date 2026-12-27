"""페이퍼 브로커 (Task 11-1). 실제 브로커와 같은 주문 포트(`OrderPort`)를 구현한다.

- 접수 시점에 바로 체결될 가격(매수 지정가 ≥ 최우선 매도호가, 매도 지정가 ≤ 최우선 매수호가)이면 즉시 체결한다.
  실제로도 이런 주문은 상대 호가를 바로 가져간다. 호가를 모르면(WS 호가 미수신) 아래 규칙만 쓴다.
- 대기 중인 지정가 매수는 실시간 체결가가 지정가 **미만**일 때만 체결한다(같은 가격은 미체결, 보수적).
  매도는 체결가가 지정가 **초과**일 때 체결한다.
- 체결 수량은 들어온 체결량만큼(부분 체결). 수수료는 누적 체결대금 × 수수료율(올림)의 누적값.
- `clientOrderId` 10분 멱등성, 반대 방향 미체결 거부, 장 종료 시 DAY 주문 자동 취소를 흉내 낸다.
- 시험용 장애 주입: 접수 후 응답 유실(타임아웃), 접수 전 타임아웃, 409 request-in-progress.
"""

from __future__ import annotations

import itertools
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from toss_trader.broker import ApiError, UnknownOutcomeError
from toss_trader.models import Order, OrderAck, OrderStatus
from toss_trader.money import estimate_commission

KST = ZoneInfo("Asia/Seoul")
IDEMPOTENCY_WINDOW = timedelta(minutes=10)


@dataclass
class _PaperOrder:
    order_id: str
    client_order_id: str
    payload: dict[str, Any]
    ordered_at: datetime
    status: str = OrderStatus.PENDING
    filled_qty: int = 0
    filled_amount: int = 0
    commission: int = 0
    parent_order_id: str | None = None

    @property
    def symbol(self) -> str:
        return self.payload["symbol"]

    @property
    def side(self) -> str:
        return self.payload["side"]

    @property
    def qty(self) -> int:
        return int(self.payload["quantity"])

    @property
    def price(self) -> int:
        return int(self.payload["price"])

    def to_model(self) -> Order:
        avg = (Decimal(self.filled_amount) / self.filled_qty).quantize(Decimal("0.01")) if self.filled_qty else None
        return Order.model_validate({
            "orderId": self.order_id, "symbol": self.symbol, "side": self.side, "orderType": "LIMIT",
            "quantity": self.qty, "price": self.price, "status": self.status,
            "orderedAt": self.ordered_at.isoformat(), "originalOrderId": self.parent_order_id,
            "execution": {"filledQuantity": self.filled_qty, "averageFilledPrice": avg,
                          "filledAmount": self.filled_amount, "commission": self.commission, "tax": 0},
        })


@dataclass
class PaperBroker:
    commission_rate: Decimal = Decimal("0.00015")
    initial_cash: int = 100_000
    now: Callable[[], datetime] = lambda: datetime.now(KST)
    cash: int = field(init=False)
    holdings: dict[str, int] = field(default_factory=dict)
    orders: dict[str, _PaperOrder] = field(default_factory=dict)
    # 장애 주입
    lose_next_ack: bool = False
    timeout_next_before_accept: bool = False
    in_progress_responses: int = 0
    reject_next: str | None = None
    listeners: list[Callable[[Order], Any]] = field(default_factory=list)
    books: dict[str, tuple[int | None, int | None]] = field(default_factory=dict)  # 종목 → (매도1호가, 매수1호가)
    # 재시작해도 이전 실행의 주문번호와 겹치지 않도록 실행마다 다른 접두어를 쓴다
    id_prefix: str = field(default_factory=lambda: "P" + uuid.uuid4().hex[:6])
    _ids: Any = field(default_factory=lambda: itertools.count(1))

    def __post_init__(self) -> None:
        self.cash = self.initial_cash

    # ------------------------------------------------------------ 주문 포트

    async def place_order(self, payload: dict[str, Any]) -> OrderAck:
        now = self.now()
        key = payload["clientOrderId"]
        if self.in_progress_responses > 0:
            self.in_progress_responses -= 1
            raise ApiError(409, "request-in-progress", "처리 중")
        existing = next((o for o in self.orders.values() if o.client_order_id == key), None)
        if existing and now - existing.ordered_at < IDEMPOTENCY_WINDOW:
            if existing.payload != payload:
                raise ApiError(422, "idempotency-key-conflict", "같은 키에 다른 내용")
            return OrderAck(orderId=existing.order_id, clientOrderId=key)
        if self.timeout_next_before_accept:
            self.timeout_next_before_accept = False
            raise UnknownOutcomeError("ReadTimeout")
        if self.reject_next:
            code, self.reject_next = self.reject_next, None
            raise ApiError(422, code, "거부")
        if payload.get("orderType") != "LIMIT" or int(payload["quantity"]) < 1:
            raise ApiError(400, "invalid-request", "LIMIT, 정수 수량만")
        opposite = "SELL" if payload["side"] == "BUY" else "BUY"
        if any(o.symbol == payload["symbol"] and o.side == opposite and o.status in _OPEN for o in self.orders.values()):
            raise ApiError(422, "opposite-pending-order-exists", "반대 방향 미체결 주문")
        if payload["side"] == "SELL" and int(payload["quantity"]) > self.holdings.get(payload["symbol"], 0):
            raise ApiError(422, "insufficient-sellable-quantity", "매도 가능 수량 부족")
        if payload["side"] == "BUY":
            need = int(payload["quantity"]) * int(payload["price"])
            if need + estimate_commission(need, self.commission_rate) > self.cash - self._reserved_cash():
                raise ApiError(422, "insufficient-buying-power", "매수 가능 금액 부족")
        order = _PaperOrder(self._next_id(), key, dict(payload), now)
        self.orders[order.order_id] = order
        self._emit(order)
        ask, bid = self.books.get(order.symbol, (None, None))
        if (order.side == "BUY" and ask is not None and ask <= order.price) or (
            order.side == "SELL" and bid is not None and bid >= order.price
        ):
            self._fill(order, order.qty)  # 바로 체결될 가격의 지정가
        if self.lose_next_ack:
            self.lose_next_ack = False
            raise UnknownOutcomeError("ReadTimeout")
        return OrderAck(orderId=order.order_id, clientOrderId=key)

    async def cancel_order(self, order_id: str) -> OrderAck:
        o = self.orders.get(order_id)
        if o is None:
            raise ApiError(404, "order-not-found", order_id)
        if o.status not in _OPEN:
            raise ApiError(422, "order-not-cancelable", o.status)
        o.status = OrderStatus.CANCELED
        self._emit(o)
        cancel_id = self._next_id()
        return OrderAck(orderId=cancel_id)

    async def get_order(self, order_id: str) -> Order:
        o = self.orders.get(order_id)
        if o is None:
            raise ApiError(404, "order-not-found", order_id)
        return o.to_model()

    async def list_orders(self, status: str = "OPEN", **params: Any) -> list[Order]:
        sym = params.get("symbol")
        want_open = status == "OPEN"
        return [o.to_model() for o in self.orders.values()
                if (o.status in _OPEN) == want_open and (sym is None or o.symbol == sym)]

    async def get_buying_power(self) -> int:
        return self.cash - self._reserved_cash()

    # ------------------------------------------------------------ 시장 시뮬레이션

    def on_trade(self, symbol: str, price: int, volume: int) -> None:
        for o in list(self.orders.values()):
            if o.symbol != symbol or o.status not in _OPEN:
                continue
            crosses = price < o.price if o.side == "BUY" else price > o.price
            if not crosses:
                continue
            fill = min(o.qty - o.filled_qty, volume)
            if fill <= 0:
                continue
            volume -= fill
            self._fill(o, fill)

    def on_orderbook(self, symbol: str, best_ask: int | None, best_bid: int | None) -> None:
        self.books[symbol] = (best_ask, best_bid)

    def _fill(self, o: _PaperOrder, fill: int) -> None:
        amount = fill * o.price  # 지정가에 체결
        o.filled_qty += fill
        o.filled_amount += amount
        new_comm = estimate_commission(o.filled_amount, self.commission_rate)
        d_comm, o.commission = new_comm - o.commission, new_comm
        if o.side == "BUY":
            self.cash -= amount + d_comm
            self.holdings[o.symbol] = self.holdings.get(o.symbol, 0) + fill
        else:
            self.cash += amount - d_comm
            self.holdings[o.symbol] -= fill
        o.status = OrderStatus.FILLED if o.filled_qty == o.qty else OrderStatus.PARTIAL_FILLED
        self._emit(o)

    def close_market(self) -> None:
        """정규장 종료: DAY 주문 미체결분 자동 취소."""
        for o in self.orders.values():
            if o.status in _OPEN:
                o.status = OrderStatus.CANCELED
                self._emit(o)

    def _next_id(self) -> str:
        return f"{self.id_prefix}-{next(self._ids):06d}"

    def deposit(self, amount: int) -> None:
        """가상 계좌에 현금을 넣는다(페이퍼·관찰 모드에서 운용 자금을 늘릴 때의 가상 입금)."""
        if amount <= 0:
            raise ValueError("입금액은 양수여야 함")
        self.cash += amount

    def restore(self, cash: int, holdings: dict[str, int]) -> None:
        """재시작 시 원장 기준으로 가상 잔고를 되살린다(페이퍼 주문은 메모리에만 있어 사라진다)."""
        self.cash = cash
        self.holdings = {k: v for k, v in holdings.items() if v > 0}
        self.orders.clear()

    def _reserved_cash(self) -> int:
        total = 0
        for o in self.orders.values():
            if o.side == "BUY" and o.status in _OPEN:
                rest = (o.qty - o.filled_qty) * o.price
                total += rest + estimate_commission(rest, self.commission_rate)
        return total

    def _emit(self, o: _PaperOrder) -> None:
        for cb in self.listeners:
            cb(o.to_model())


_OPEN = {OrderStatus.PENDING, OrderStatus.PARTIAL_FILLED}
