"""주문 실행기와 상태 머신 (계획서 9절, Task 11). `ApprovedOrder`만 받는다.

내부 상태
    INTENT_CREATED → RISK_APPROVED → (승인 모드) AWAITING_USER → USER_APPROVED
      → SUBMITTING → ACCEPTED → PARTIALLY_FILLED → FILLED
                              ↘ CANCELING → CANCELED
                              ↘ REJECTED
                 ↘ UNKNOWN → 9.3 해결 절차 (→ ACCEPTED… / NOT_SUBMITTED / UNKNOWN+HALT_ALL)
                 ↘ EXPIRED

- 주문 생성 전에 SUBMITTING과 clientOrderId를 먼저 기록한다(전송 중 죽어도 흔적이 남음).
- 같은 intent를 두 번 제출해도 주문은 1건이다.
- 접수(ack)는 체결이 아니다. 체결은 주문 이벤트(WS)·상세 조회로만 원장에 반영한다(누적값 차분).
- 주문 생성은 자동 재시도하지 않는다. 결과를 모르면 9.3 절차로만 해결한다.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from toss_trader.broker import ApiError, UnknownOutcomeError
from toss_trader.ledger import Ledger, LedgerError
from toss_trader.live_broker import LiveTradingDisabled
from toss_trader.logsetup import get_logger
from toss_trader.models import Order, OrderAck, OrderStatus
from toss_trader.risk import ApprovedOrder, HaltState, is_genuine

log = get_logger(__name__)
KST = ZoneInfo("Asia/Seoul")

# 서버의 clientOrderId 멱등 키는 10분 뒤 만료된다. 경계 시점에 같은 키로 재전송하면 새 주문이 될 수 있으므로
# 재요청은 8분 안에서만 한다(2분 여유). 그 뒤에는 재주문하지 않고 조회로만 판단한다.
IDEMPOTENCY_WINDOW = timedelta(minutes=8)
IN_PROGRESS_RETRY_SEC = 3.0
IN_PROGRESS_RETRIES = 3
MATCH_WINDOW = timedelta(minutes=2)


class IntentState(StrEnum):
    INTENT_CREATED = "INTENT_CREATED"
    RISK_APPROVED = "RISK_APPROVED"
    AWAITING_USER = "AWAITING_USER"
    USER_APPROVED = "USER_APPROVED"
    SUBMITTING = "SUBMITTING"
    ACCEPTED = "ACCEPTED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELING = "CANCELING"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"
    NOT_SUBMITTED = "NOT_SUBMITTED"
    EXPIRED = "EXPIRED"


SUBMITTABLE = {IntentState.INTENT_CREATED, IntentState.RISK_APPROVED, IntentState.USER_APPROVED}
OPEN_STATES = {IntentState.SUBMITTING, IntentState.ACCEPTED, IntentState.PARTIALLY_FILLED, IntentState.CANCELING,
               IntentState.UNKNOWN}
TERMINAL = {IntentState.FILLED, IntentState.CANCELED, IntentState.REJECTED, IntentState.NOT_SUBMITTED,
            IntentState.EXPIRED}

# 브로커 상태 → 내부 상태 (9.2)
STATUS_MAP = {
    OrderStatus.PENDING: IntentState.ACCEPTED,
    OrderStatus.PARTIAL_FILLED: IntentState.PARTIALLY_FILLED,
    OrderStatus.FILLED: IntentState.FILLED,
    OrderStatus.CANCELED: IntentState.CANCELED,
    OrderStatus.REJECTED: IntentState.REJECTED,
    OrderStatus.PENDING_CANCEL: IntentState.CANCELING,
    OrderStatus.PENDING_REPLACE: IntentState.CANCELING,
}
REJECT_ALERT_CODES = {"insufficient-buying-power", "stock-restricted", "price-out-of-range", "order-hours-closed"}


class OrderPort(Protocol):
    async def place_order(self, payload: dict[str, Any]) -> OrderAck: ...
    async def cancel_order(self, order_id: str) -> OrderAck: ...
    async def get_order(self, order_id: str) -> Order: ...
    async def list_orders(self, status: str = "OPEN", **params: Any) -> list[Order]: ...


HaltHook = Callable[[HaltState, str], Any]


def client_order_id(intent_id: str, created: datetime, attempt: int) -> str:
    """`t{yyMMdd}-{intent 앞 8자}-{시도번호}` (최대 36자, [A-Za-z0-9_-])."""
    return f"t{created:%y%m%d}-{intent_id[:8]}-{attempt}"


def build_payload(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "clientOrderId": row["client_order_id"],
        "symbol": row["symbol"],
        "side": row["side"],
        "orderType": "LIMIT",
        "quantity": int(row["qty"]),
        "price": int(row["limit_price"]),
        "timeInForce": "DAY",
    }


class Executor:
    def __init__(
        self,
        ledger: Ledger,
        port: OrderPort,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(KST),
        on_halt: HaltHook | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.ledger = ledger
        self.port = port
        self._now = now
        self._on_halt = on_halt
        self._sleep = sleep

    # ------------------------------------------------------------ intent 저장

    def create_intent(
        self, *, symbol: str, side: str, qty: int, limit_price: int, dossier_id: int | None, reason: str = ""
    ) -> str:
        intent_id = uuid.uuid4().hex
        with self.ledger.tx() as c:
            sig = c.execute("INSERT INTO signals(dossier_id, symbol, action, reason) VALUES (?,?,?,?)",
                            (dossier_id, symbol, side, reason))
            now = self._now().isoformat()
            c.execute(
                "INSERT INTO order_intents(intent_id, signal_id, symbol, side, qty, limit_price, state, created_at, "
                "updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (intent_id, sig.lastrowid, symbol, side, qty, limit_price, IntentState.INTENT_CREATED.value, now, now),
            )
        return intent_id

    def intent(self, intent_id: str) -> dict[str, Any] | None:
        cur = self.ledger.conn.execute("SELECT * FROM order_intents WHERE intent_id=?", (intent_id,))
        row = cur.fetchone()
        return dict(zip([d[0] for d in cur.description], row)) if row else None

    def set_state(self, intent_id: str, state: IntentState, **fields: Any) -> None:
        sets = ["state=?", "updated_at=?"]
        vals: list[Any] = [state.value, self._now().isoformat()]
        for k, v in fields.items():
            sets.append(f"{k}=?")
            vals.append(v)
        self.ledger.conn.execute(f"UPDATE order_intents SET {', '.join(sets)} WHERE intent_id=?", (*vals, intent_id))
        log.info("intent_state", intent=intent_id[:8], state=state.value)

    def intents_in(self, states: set[IntentState]) -> list[dict[str, Any]]:
        marks = ",".join("?" * len(states))
        cur = self.ledger.conn.execute(
            f"SELECT * FROM order_intents WHERE state IN ({marks}) ORDER BY created_at", [s.value for s in states]
        )
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def unknown_count(self) -> int:
        return len(self.intents_in({IntentState.UNKNOWN}))

    def _alert(self, level: str, code: str, message: str) -> None:
        self.ledger.add_alert(level, code, message)
        self.ledger.log_event(level, code, message)

    async def _halt(self, state: HaltState, reason: str) -> None:
        self._alert("CRITICAL", state.value, reason)
        if self._on_halt is not None:
            r = self._on_halt(state, reason)
            if asyncio.iscoroutine(r):
                await r

    # ------------------------------------------------------------ 제출

    async def submit(self, order: ApprovedOrder) -> IntentState:
        if type(order) is not ApprovedOrder:
            raise TypeError(f"실행기는 ApprovedOrder만 받는다: {type(order).__name__}")
        if not is_genuine(order):
            raise PermissionError("위험 게이트가 발급하지 않은 ApprovedOrder")
        now = self._now()
        order.ensure_valid(now)
        row = self.intent(order.intent_id)
        if row is None:
            raise ValueError(f"intent 없음: {order.intent_id}")
        state = IntentState(row["state"])
        if state not in SUBMITTABLE:
            log.warning("duplicate_submit_ignored", intent=order.intent_id[:8], state=state.value)
            return state
        if (row["symbol"], row["side"], row["qty"], row["limit_price"]) != (
            order.symbol, order.side, order.qty, order.limit_price
        ):
            raise ValueError("ApprovedOrder 내용이 intent와 다름")
        created = datetime.fromisoformat(row["created_at"])
        coid = client_order_id(order.intent_id, created, row["attempt"])
        self.set_state(order.intent_id, IntentState.SUBMITTING, client_order_id=coid, submitted_at=now.isoformat())
        payload = build_payload({**row, "client_order_id": coid})
        try:
            ack = await self.port.place_order(payload)
        except UnknownOutcomeError as e:
            self.set_state(order.intent_id, IntentState.UNKNOWN)
            self._alert("CRITICAL", "ORDER_UNKNOWN", f"intent={order.intent_id[:8]} {e}")
            return await self.resolve_unknown(order.intent_id)
        except ApiError as e:
            return await self._on_submit_error(order.intent_id, e)
        except LiveTradingDisabled as e:  # 전송 전에 거부됨 → 주문 없음이 확실
            self.set_state(order.intent_id, IntentState.NOT_SUBMITTED,
                           risk_result_json=json.dumps({"live_disabled": str(e)}, ensure_ascii=False))
            self._alert("WARN", "LIVE_TRADING_DISABLED", str(e))
            return IntentState.NOT_SUBMITTED
        await self._link(order.intent_id, ack.order_id)
        return IntentState(self.intent(order.intent_id)["state"])  # type: ignore[index]

    async def _on_submit_error(self, intent_id: str, e: ApiError) -> IntentState:
        if e.status == 409 and e.code == "request-in-progress":
            self.set_state(intent_id, IntentState.UNKNOWN)
            return await self.resolve_unknown(intent_id)
        self.set_state(intent_id, IntentState.REJECTED, risk_result_json=json.dumps({"broker_error": e.code}))
        if e.code == "idempotency-key-conflict":
            await self._halt(HaltState.HALT_ALL, f"idempotency-key-conflict intent={intent_id[:8]}")
        else:
            level = "WARN" if e.code in REJECT_ALERT_CODES else "ERROR"
            self._alert(level, "ORDER_REJECTED", f"intent={intent_id[:8]} {e.status} {e.code}")
        return IntentState.REJECTED

    async def _link(self, intent_id: str, order_id: str) -> None:
        self.ledger.conn.execute(
            "INSERT INTO broker_orders(order_id, intent_id, status, last_synced_at) VALUES (?,?,?,?) "
            "ON CONFLICT(order_id) DO UPDATE SET intent_id=excluded.intent_id",
            (order_id, intent_id, OrderStatus.PENDING, self._now().isoformat()),
        )
        self.set_state(intent_id, IntentState.ACCEPTED)
        self._alert("INFO", "ORDER_ACCEPTED", f"intent={intent_id[:8]} order={order_id}")
        try:  # 접수 직후 이미 들어온 체결이 있으면 반영
            await self.on_order_update(await self.port.get_order(order_id))
        except ApiError as e:
            log.warning("post_ack_sync_failed", order=order_id, code=e.code)

    # ------------------------------------------------------------ 9.3 UNKNOWN 해결

    async def resolve_unknown(self, intent_id: str) -> IntentState:
        row = self.intent(intent_id)
        assert row is not None
        submitted = datetime.fromisoformat(row["submitted_at"])
        payload = build_payload(row)
        if self._now() - submitted < IDEMPOTENCY_WINDOW:  # 8분 이내만 같은 키 재요청
            for attempt in range(IN_PROGRESS_RETRIES + 1):
                try:
                    ack = await self.port.place_order(payload)  # 같은 키·같은 payload → 기존 결과 반환
                except ApiError as e:
                    if e.status == 409 and e.code == "request-in-progress" and attempt < IN_PROGRESS_RETRIES:
                        await self._sleep(IN_PROGRESS_RETRY_SEC)
                        continue
                    if e.code == "idempotency-key-conflict":
                        await self._halt(HaltState.HALT_ALL, f"idempotency-key-conflict intent={intent_id[:8]}")
                        return IntentState.UNKNOWN
                    log.warning("unknown_retry_failed", code=e.code)
                    break
                except UnknownOutcomeError:
                    break
                await self._link(intent_id, ack.order_id)
                self._alert("INFO", "ORDER_UNKNOWN_RESOLVED", f"intent={intent_id[:8]} 같은 키 재조회로 연결")
                return IntentState(self.intent(intent_id)["state"])  # type: ignore[index]
        return await self._match_by_query(row, submitted)

    async def _match_by_query(self, row: dict[str, Any], submitted: datetime) -> IntentState:
        intent_id = row["intent_id"]
        today = self._now().date().isoformat()
        try:
            orders = await self.port.list_orders("OPEN", symbol=row["symbol"])
            orders += await self.port.list_orders("CLOSED", symbol=row["symbol"], **{"from": today})
        except (ApiError, UnknownOutcomeError) as e:
            self._alert("CRITICAL", "ORDER_UNKNOWN_UNRESOLVED", f"intent={intent_id[:8]} 조회 실패 {e}")
            return IntentState.UNKNOWN
        linked = {r[0] for r in self.ledger.conn.execute("SELECT order_id FROM broker_orders WHERE intent_id IS NOT NULL")}
        matches = {
            o.order_id: o for o in orders
            if o.order_id not in linked and o.symbol == row["symbol"] and o.side == row["side"]
            and o.quantity == row["qty"] and o.price == row["limit_price"]
            and o.ordered_at is not None and abs(o.ordered_at - submitted) <= MATCH_WINDOW
        }
        if len(matches) == 1:
            order_id = next(iter(matches))
            await self._link(intent_id, order_id)
            self._alert("INFO", "ORDER_UNKNOWN_RESOLVED", f"intent={intent_id[:8]} 조회 매칭 order={order_id}")
            return IntentState(self.intent(intent_id)["state"])  # type: ignore[index]
        if not matches:
            self.set_state(intent_id, IntentState.NOT_SUBMITTED)
            self._alert("WARN", "ORDER_NOT_SUBMITTED", f"intent={intent_id[:8]} 접수 흔적 없음 → 미제출 확정")
            return IntentState.NOT_SUBMITTED
        await self._halt(HaltState.HALT_ALL, f"intent={intent_id[:8]} 후보 주문 {len(matches)}건 — 사람이 판단")
        return IntentState.UNKNOWN

    # ------------------------------------------------------------ 주문 이벤트·재동기화

    async def on_order_update(self, order: Order, *, restore_from_canceling: bool = False) -> None:
        """주문 이벤트·조회 결과 반영. `restore_from_canceling`은 취소가 거부·실패해 원주문이 아직 살아 있을 때
        CANCELING에서 원래 상태(접수·부분 체결)로 되돌리기 위해 쓴다."""
        now = self._now().isoformat()
        c = self.ledger.conn
        intent_id = self._intent_for(order)
        c.execute(
            "INSERT INTO broker_orders(order_id, intent_id, parent_order_id, status, raw_json, last_synced_at) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(order_id) DO UPDATE SET status=excluded.status, "
            "raw_json=excluded.raw_json, last_synced_at=excluded.last_synced_at, "
            "intent_id=COALESCE(broker_orders.intent_id, excluded.intent_id), "
            "parent_order_id=COALESCE(broker_orders.parent_order_id, excluded.parent_order_id)",
            (order.order_id, intent_id, order.parent_order_id, order.status, order.model_dump_json(by_alias=False), now),
        )
        status = order.status or ""
        if not OrderStatus.is_known(status):
            self._alert("CRITICAL", "UNKNOWN_STATUS", f"order={order.order_id} status={status}")
            await self._halt(HaltState.HALT_BUY, f"모르는 주문 상태 {status}")
            return
        if order.execution.filled_quantity > 0 and order.symbol and order.side:
            self._record_fill(order)
        if intent_id is None:
            return
        if status == OrderStatus.REPLACED:
            return  # 새 orderId가 originalOrderId로 같은 intent에 이어진다
        if status in (OrderStatus.CANCEL_REJECTED, OrderStatus.REPLACE_REJECTED):
            parent = self._parent_of(order)
            self._alert("WARN", status, f"order={order.order_id} 원주문={parent or '모름'}")
            if parent:
                await self.on_order_update(await self.port.get_order(parent), restore_from_canceling=True)
            return
        new_state = STATUS_MAP[status]
        cur = IntentState(self.intent(intent_id)["state"])  # type: ignore[index]
        if cur in TERMINAL and cur is not IntentState.NOT_SUBMITTED:
            return
        if (
            cur is IntentState.CANCELING
            and new_state in (IntentState.ACCEPTED, IntentState.PARTIALLY_FILLED)
            and not restore_from_canceling
        ):
            return
        if new_state is not cur:
            self.set_state(intent_id, new_state)
            if new_state in (IntentState.FILLED, IntentState.CANCELED, IntentState.REJECTED):
                self._alert("INFO", f"ORDER_{new_state.value}", f"intent={intent_id[:8]} order={order.order_id}")

    def _parent_of(self, order: Order) -> str | None:
        """원주문 번호. 토스 응답에는 이 필드가 없으므로 취소 요청 때 원장에 기록해 둔 값을 쓴다."""
        if order.parent_order_id:
            return order.parent_order_id
        row = self.ledger.conn.execute(
            "SELECT parent_order_id FROM broker_orders WHERE order_id=?", (order.order_id,)).fetchone()
        return row[0] if row and row[0] else None

    def _intent_for(self, order: Order) -> str | None:
        c = self.ledger.conn
        row = c.execute("SELECT intent_id FROM broker_orders WHERE order_id=?", (order.order_id,)).fetchone()
        if row and row[0]:
            return row[0]
        if order.parent_order_id:
            row = c.execute("SELECT intent_id FROM broker_orders WHERE order_id=?", (order.parent_order_id,)).fetchone()
            if row and row[0]:
                return row[0]
        return None

    def _record_fill(self, order: Order) -> None:
        ex = order.execution
        amount = ex.filled_amount
        if amount is None and ex.average_filled_price is not None:
            amount = int((ex.average_filled_price * ex.filled_quantity).to_integral_value())
        if amount is None:
            self._alert("ERROR", "FILL_AMOUNT_MISSING", f"order={order.order_id}")
            return
        try:
            delta = self.ledger.record_fill(
                order.order_id, order.symbol, order.side, ex.filled_quantity, amount, ex.commission, ex.tax,
                self._now().isoformat(), ex.average_filled_price,
            )
        except LedgerError as e:
            self._alert("CRITICAL", "LEDGER_FILL_ERROR", f"order={order.order_id} {e}")
            raise
        if delta:
            self._alert("INFO", "ORDER_FILL", f"{order.side} {order.symbol} +{delta.qty_delta}주 "
                                              f"{delta.amount_delta:,}원 (누적 {ex.filled_quantity})")

    async def sync(self) -> None:
        """재연결·재시작 후 REST로 주문 상태를 다시 맞춘다."""
        today = self._now().date().isoformat()
        orders = await self.port.list_orders("OPEN")
        orders += await self.port.list_orders("CLOSED", **{"from": today})
        for o in orders:
            await self.on_order_update(o)
        for row in self.intents_in({IntentState.UNKNOWN}):
            await self.resolve_unknown(row["intent_id"])

    # ------------------------------------------------------------ 취소

    async def cancel_intent(self, intent_id: str) -> None:
        row = self.intent(intent_id)
        if row is None or IntentState(row["state"]) not in (IntentState.ACCEPTED, IntentState.PARTIALLY_FILLED):
            return
        order_ids = [r[0] for r in self.ledger.conn.execute(
            "SELECT order_id FROM broker_orders WHERE intent_id=? AND status IN (?,?)",
            (intent_id, OrderStatus.PENDING, OrderStatus.PARTIAL_FILLED))]
        self.set_state(intent_id, IntentState.CANCELING)
        for oid in order_ids:
            try:
                ack = await self.port.cancel_order(oid)
            except ApiError as e:
                self._alert("WARN", "CANCEL_FAILED", f"order={oid} {e.code}")
                await self.on_order_update(await self.port.get_order(oid), restore_from_canceling=True)
                continue
            # 취소 응답의 새 orderId에 원주문·intent를 연결한다(이벤트가 먼저 와서 행이 있어도 채운다)
            self.ledger.conn.execute(
                "INSERT INTO broker_orders(order_id, intent_id, parent_order_id, status, last_synced_at) "
                "VALUES (?,?,?,?,?) ON CONFLICT(order_id) DO UPDATE SET "
                "intent_id=COALESCE(broker_orders.intent_id, excluded.intent_id), "
                "parent_order_id=COALESCE(broker_orders.parent_order_id, excluded.parent_order_id)",
                (ack.order_id, intent_id, oid, "CANCEL_REQUEST", self._now().isoformat()))
            await self.on_order_update(await self.port.get_order(oid))

    async def cancel_open(self, side: str | None = "BUY") -> int:
        n = 0
        for row in self.intents_in({IntentState.ACCEPTED, IntentState.PARTIALLY_FILLED}):
            if side is None or row["side"] == side:
                await self.cancel_intent(row["intent_id"])
                n += 1
        return n

    def expire(self, intent_id: str, reason: str) -> None:
        self.set_state(intent_id, IntentState.EXPIRED, risk_result_json=json.dumps({"expired": reason}))

    def open_buy_reservation_krw(self, commission_rate: Decimal) -> int:
        """미체결 매수 예약금(추정 수수료 포함) — buy_budget 계산용."""
        from toss_trader.money import estimate_commission

        total = 0
        for row in self.intents_in(OPEN_STATES):
            if row["side"] != "BUY":
                continue
            filled = self.ledger.conn.execute(
                "SELECT COALESCE(SUM(f.qty_delta),0) FROM fills f JOIN broker_orders b ON b.order_id=f.order_id "
                "WHERE b.intent_id=?", (row["intent_id"],)).fetchone()[0]
            rest = (row["qty"] - filled) * row["limit_price"]
            total += rest + estimate_commission(rest, commission_rate)
        return total
