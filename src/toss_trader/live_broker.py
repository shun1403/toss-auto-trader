"""실주문 어댑터 (계획서 4.3, Task 12). 기능 플래그 뒤에 있다.

주문 **생성**은 세 조건을 모두 만족할 때만 전송한다:
    LIVE_TRADING=true  그리고  state/LIVE_ARMED 파일 존재  그리고  모드 approve 또는 auto
취소·조회는 위험을 줄이는 동작이므로 플래그와 무관하게 허용한다(긴급정지 `stop`이 항상 동작하도록).

- payload: {clientOrderId, symbol, side, orderType: "LIMIT", quantity, price, timeInForce: "DAY"}만.
  형식이 어긋나면 전송하지 않는다.
- 주문 생성은 자동 재시도하지 않는다(`retry=False`). 타임아웃·5xx면 `UnknownOutcomeError` → 9.3 절차.
- 응답은 접수 확인일 뿐이다. 체결은 WS 이벤트·주문 상세로만 반영한다.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from toss_trader.broker import TossClient
from toss_trader.config import Mode
from toss_trader.logsetup import get_logger
from toss_trader.models import Order, OrderAck

log = get_logger(__name__)

PAYLOAD_KEYS = {"clientOrderId", "symbol", "side", "orderType", "quantity", "price", "timeInForce"}
CLIENT_ORDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,36}$")


class LiveTradingDisabled(RuntimeError):
    pass


def transmission_allowed(live_trading: bool, armed_file: Path, mode: Mode) -> bool:
    return bool(live_trading) and Path(armed_file).exists() and mode in (Mode.APPROVE, Mode.AUTO)


def validate_payload(p: dict[str, Any]) -> None:
    if set(p) != PAYLOAD_KEYS:
        raise ValueError(f"주문 payload 키 오류: {sorted(set(p) ^ PAYLOAD_KEYS)}")
    if not CLIENT_ORDER_ID_RE.match(str(p["clientOrderId"])):
        raise ValueError("clientOrderId 형식 오류")
    if p["orderType"] != "LIMIT" or p["timeInForce"] != "DAY":
        raise ValueError("LIMIT·DAY 주문만 허용")
    if p["side"] not in ("BUY", "SELL"):
        raise ValueError("side 오류")
    for k in ("quantity", "price"):
        v = p[k]
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            raise ValueError(f"{k}는 양의 정수여야 함")


class LiveOrderAdapter:
    def __init__(self, client: TossClient, *, live_trading: bool, armed_file: Path, mode: Callable[[], Mode]):
        self._client = client
        self._live = live_trading
        self._armed = Path(armed_file)
        self._mode = mode

    async def place_order(self, payload: dict[str, Any]) -> OrderAck:
        mode = self._mode()
        if not transmission_allowed(self._live, self._armed, mode):
            raise LiveTradingDisabled(
                f"실주문 전송 조건 미충족: LIVE_TRADING={self._live}, LIVE_ARMED={self._armed.exists()}, mode={mode.value}"
            )
        validate_payload(payload)
        log.warning("live_order_send", client_order_id=payload["clientOrderId"], side=payload["side"],
                    symbol=payload["symbol"], qty=payload["quantity"], price=payload["price"])
        body = {**payload, "quantity": str(payload["quantity"]), "price": str(payload["price"])}  # 스펙: decimal 문자열
        data = await self._client.request("POST", "/api/v1/orders", json=body, account=True, retry=False)
        return OrderAck.model_validate(data)

    async def cancel_order(self, order_id: str) -> OrderAck:
        data = await self._client.request("POST", f"/api/v1/orders/{order_id}/cancel", json={}, account=True,
                                          retry=False)
        return OrderAck.model_validate(data)

    async def get_order(self, order_id: str) -> Order:
        return await self._client.get_order(order_id)

    async def list_orders(self, status: str = "OPEN", **params: Any) -> list[Order]:
        return await self._client.list_orders(status, **params)
