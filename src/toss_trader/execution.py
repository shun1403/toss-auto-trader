"""주문 실행기. `ApprovedOrder`만 받는다 (Task 4-4). 상태 머신은 Task 11에서 확장한다."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from toss_trader.risk import ApprovedOrder, is_genuine

KST = ZoneInfo("Asia/Seoul")


class OrderPort(Protocol):
    async def place(self, order: ApprovedOrder) -> Any: ...


class Executor:
    def __init__(self, broker: OrderPort, *, now: Callable[[], datetime] = lambda: datetime.now(KST)):
        self._broker = broker
        self._now = now

    async def submit(self, order: ApprovedOrder) -> Any:
        if type(order) is not ApprovedOrder:
            raise TypeError(f"실행기는 ApprovedOrder만 받는다: {type(order).__name__}")
        if not is_genuine(order):
            raise PermissionError("위험 게이트가 발급하지 않은 ApprovedOrder")
        order.ensure_valid(self._now())
        return await self._broker.place(order)
