import sys
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_risk import RISK, DossierRef, buy_req, ctx, holding_ctx, sell_req  # noqa: E402

from toss_trader.approval import ApprovalError, ApprovalQueue  # noqa: E402
from toss_trader.broker import UnknownOutcomeError  # noqa: E402
from toss_trader.config import Mode  # noqa: E402
from toss_trader.execution import Executor, IntentState, client_order_id  # noqa: E402
from toss_trader.ledger import Ledger  # noqa: E402
from toss_trader.models import Order  # noqa: E402
from toss_trader.paper_broker import PaperBroker  # noqa: E402
from toss_trader.risk import HaltState, Reject, RiskResult, evaluate  # noqa: E402
from toss_trader.strategy import ForceSignalNotAllowed, force_signal  # noqa: E402

KST = ZoneInfo("Asia/Seoul")
T0 = datetime(2026, 11, 3, 15, 0, 5, tzinfo=KST)


class Clock:
    def __init__(self, t=T0):
        self.t = t
        self.sleeps = []

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.sleeps.append(s)
        self.t += timedelta(seconds=s)


class Harness:
    def __init__(self, tmp_path, port=None):
        self.clock = Clock()
        self.ledger = Ledger.open(tmp_path / "t.sqlite3")
        self.ledger.ensure_initial(100_000)
        self.paper = PaperBroker(now=self.clock)
        self.events = []
        self.paper.listeners.append(self.events.append)
        self.halts = []
        self.ex = Executor(self.ledger, port or self.paper, now=self.clock, sleep=self.clock.sleep,
                           on_halt=lambda s, r: self.halts.append((s, r)))

    async def drain(self):
        while self.events:
            await self.ex.on_order_update(self.events.pop(0))

    def intent(self, side="BUY", qty=2, price=26_105):
        return self.ex.create_intent(symbol="496080", side=side, qty=qty, limit_price=price, dossier_id=None)

    def approved(self, intent_id, side="BUY", qty=2, price=26_105):
        now = self.clock()
        if side == "BUY":
            req = buy_req(qty=qty, limit_price=price, intent_id=intent_id)
            context = ctx(now=now, price_at=now, dossier=DossierRef(7, "496080", "BUY", now))
        else:
            req = sell_req(qty=qty, limit_price=price, intent_id=intent_id)
            context = holding_ctx(now=now, price_at=now, price=price)
        result = evaluate(req, context, RISK)
        assert result.approved, result.rejects
        return result.order

    def state(self, iid):
        return IntentState(self.ex.intent(iid)["state"])

    def alerts(self, code):
        return self.ledger.conn.execute("SELECT COUNT(*) FROM alerts WHERE code=?", (code,)).fetchone()[0]


@pytest.fixture
def h(tmp_path):
    return Harness(tmp_path)


def test_client_order_id_format():
    coid = client_order_id("abcdef1234567890", datetime(2026, 11, 3, tzinfo=KST), 1)
    assert coid == "t261103-abcdef12-1" and len(coid) <= 36


async def test_paper_marketable_limit_fills_immediately(h):
    """매수 지정가가 최우선 매도호가 이상이면 실제처럼 접수 즉시 체결된다."""
    h.paper.on_orderbook("496080", 26_105, 26_100)
    iid = h.intent(qty=3)
    await h.ex.submit(h.approved(iid, qty=3))
    await h.drain()
    assert h.state(iid) is IntentState.FILLED
    assert h.ledger.position("496080").qty == 3 == h.paper.holdings["496080"]
    assert h.ledger.strategy_cash() == h.paper.cash

    h.clock.t += timedelta(minutes=1)
    h.paper.on_orderbook("496080", 26_110, 26_105)
    sid = h.intent(side="SELL", qty=3, price=26_105)
    await h.ex.submit(h.approved(sid, side="SELL", qty=3, price=26_105))
    await h.drain()
    assert h.state(sid) is IntentState.FILLED and h.paper.holdings["496080"] == 0
    h.ledger.check_invariant()


async def test_paper_non_marketable_limit_waits(h):
    h.paper.on_orderbook("496080", 26_110, 26_100)  # 매도호가가 지정가보다 높음
    iid = h.intent(qty=2)
    await h.ex.submit(h.approved(iid, qty=2))
    await h.drain()
    assert h.state(iid) is IntentState.ACCEPTED


async def test_day_replay_ledger_matches_paper_to_the_won(h):
    iid = h.intent(qty=3)
    assert await h.ex.submit(h.approved(iid, qty=3)) is IntentState.ACCEPTED
    h.paper.on_trade("496080", 26_105, 5)  # 같은 가격 → 미체결
    h.paper.on_trade("496080", 26_100, 1)
    await h.drain()
    assert h.state(iid) is IntentState.PARTIALLY_FILLED
    h.paper.on_trade("496080", 26_095, 1)
    h.paper.on_trade("496080", 26_090, 9)
    await h.drain()
    assert h.state(iid) is IntentState.FILLED
    assert h.ledger.position("496080").qty == 3 == h.paper.holdings["496080"]
    assert h.ledger.strategy_cash() == h.paper.cash

    h.clock.t += timedelta(minutes=1)
    sid = h.intent(side="SELL", qty=3, price=26_300)
    assert await h.ex.submit(h.approved(sid, side="SELL", qty=3, price=26_300)) is IntentState.ACCEPTED
    h.paper.on_trade("496080", 26_305, 2)
    h.paper.on_trade("496080", 26_310, 2)
    await h.drain()
    assert h.state(sid) is IntentState.FILLED
    assert h.ledger.position("496080").qty == 0 == h.paper.holdings["496080"]
    assert h.ledger.strategy_cash() == h.paper.cash
    h.ledger.check_invariant()
    assert h.alerts("ORDER_FILL") >= 3


async def test_same_intent_twice_creates_one_order(h):
    iid = h.intent()
    await h.ex.submit(h.approved(iid))
    assert await h.ex.submit(h.approved(iid)) is IntentState.ACCEPTED
    assert len(h.paper.orders) == 1


async def test_approved_order_must_match_intent(h):
    iid = h.intent(qty=2)
    with pytest.raises(ValueError):
        await h.ex.submit(h.approved(iid, qty=1))


async def test_lost_ack_within_10_min_resolved_by_same_key(h):
    h.paper.lose_next_ack = True
    iid = h.intent()
    assert await h.ex.submit(h.approved(iid)) is IntentState.ACCEPTED
    assert len(h.paper.orders) == 1
    assert h.alerts("ORDER_UNKNOWN") == 1 and h.alerts("ORDER_UNKNOWN_RESOLVED") == 1


async def test_timeout_before_accept_retry_creates_single_order(h):
    h.paper.timeout_next_before_accept = True
    iid = h.intent()
    assert await h.ex.submit(h.approved(iid)) is IntentState.ACCEPTED
    assert len(h.paper.orders) == 1


async def test_request_in_progress_retries_every_3s(h):
    h.paper.in_progress_responses = 3
    iid = h.intent()
    assert await h.ex.submit(h.approved(iid)) is IntentState.ACCEPTED
    assert h.clock.sleeps == [3.0, 3.0]


class AlwaysUnknown:
    """접수 여부를 끝까지 알려 주지 않는 포트. 옵션: 첫 호출 때 실제로 접수, 시계를 10분 넘게 이동."""

    def __init__(self, paper, clock, *, accept_first=True, jump=timedelta(0)):
        self.paper, self.clock, self.accept_first, self.jump = paper, clock, accept_first, jump
        self.calls = 0

    async def place_order(self, payload):
        self.calls += 1
        if self.calls == 1 and self.accept_first:
            await self.paper.place_order(payload)
        self.clock.t += self.jump
        raise UnknownOutcomeError("ReadTimeout")

    def __getattr__(self, name):
        return getattr(self.paper, name)


async def test_after_10_min_no_resend_match_by_query(tmp_path):
    h = Harness(tmp_path)
    port = AlwaysUnknown(h.paper, h.clock, jump=timedelta(minutes=11))
    h.ex.port = port
    iid = h.intent()
    assert await h.ex.submit(h.approved(iid)) is IntentState.ACCEPTED
    assert port.calls == 1  # 10분이 지나 재요청하지 않음
    assert len(h.paper.orders) == 1


async def test_unknown_with_no_trace_becomes_not_submitted(tmp_path):
    h = Harness(tmp_path)
    h.ex.port = AlwaysUnknown(h.paper, h.clock, accept_first=False)
    iid = h.intent()
    assert await h.ex.submit(h.approved(iid)) is IntentState.NOT_SUBMITTED
    assert h.ex.unknown_count() == 0


async def test_unknown_with_two_candidates_halts_all(tmp_path):
    h = Harness(tmp_path)
    await h.paper.place_order({"clientOrderId": "manual-1", "symbol": "496080", "side": "BUY", "orderType": "LIMIT",
                               "quantity": 1, "price": 26_105, "timeInForce": "DAY"})
    h.ex.port = AlwaysUnknown(h.paper, h.clock)
    iid = h.intent(qty=1)
    assert await h.ex.submit(h.approved(iid, qty=1)) is IntentState.UNKNOWN
    assert h.halts and h.halts[-1][0] is HaltState.HALT_ALL
    assert h.ex.unknown_count() == 1


async def test_partial_fill_then_cancel_rest(h):
    iid = h.intent(qty=3)
    await h.ex.submit(h.approved(iid, qty=3))
    h.paper.on_trade("496080", 26_100, 1)
    await h.drain()
    await h.ex.cancel_intent(iid)
    await h.drain()
    assert h.state(iid) is IntentState.CANCELED
    assert h.ledger.position("496080").qty == 1 == h.paper.holdings["496080"]
    assert h.ledger.strategy_cash() == h.paper.cash


async def test_broker_reject_and_idempotency_conflict(h):
    h.paper.reject_next = "insufficient-buying-power"
    iid = h.intent()
    assert await h.ex.submit(h.approved(iid)) is IntentState.REJECTED
    assert h.alerts("ORDER_REJECTED") == 1 and not h.halts
    h.paper.reject_next = "idempotency-key-conflict"
    iid2 = h.intent()
    assert await h.ex.submit(h.approved(iid2)) is IntentState.REJECTED
    assert h.halts[-1][0] is HaltState.HALT_ALL


async def test_market_close_auto_cancels(h):
    iid = h.intent()
    await h.ex.submit(h.approved(iid))
    h.paper.close_market()
    await h.drain()
    assert h.state(iid) is IntentState.CANCELED


async def test_cancel_open_buys_at_1515(h):
    iid = h.intent()
    await h.ex.submit(h.approved(iid))
    assert await h.ex.cancel_open("BUY") == 1
    await h.drain()
    assert h.state(iid) is IntentState.CANCELED


async def test_replaced_chain_follows_new_order(h):
    iid = h.intent(qty=2)
    await h.ex.submit(h.approved(iid))
    first = next(iter(h.paper.orders))
    await h.ex.on_order_update(Order.model_validate(
        {"orderId": first, "symbol": "496080", "side": "BUY", "quantity": 2, "price": 26105, "status": "REPLACED"}))
    await h.ex.on_order_update(Order.model_validate(
        {"orderId": "NEW1", "originalOrderId": first, "symbol": "496080", "side": "BUY", "quantity": 2,
         "price": 26110, "status": "PENDING"}))
    await h.ex.on_order_update(Order.model_validate(
        {"orderId": "NEW1", "originalOrderId": first, "symbol": "496080", "side": "BUY", "quantity": 2,
         "price": 26110, "status": "FILLED",
         "execution": {"filledQuantity": 2, "averageFilledPrice": "26110", "filledAmount": 52220, "commission": 8}}))
    assert h.state(iid) is IntentState.FILLED
    row = h.ledger.conn.execute("SELECT intent_id, parent_order_id FROM broker_orders WHERE order_id='NEW1'").fetchone()
    assert row == (iid, first)
    assert h.ledger.position("496080").qty == 2


async def test_duplicate_and_out_of_order_events_apply_once(h):
    iid = h.intent(qty=3)
    await h.ex.submit(h.approved(iid, qty=3))
    oid = next(iter(h.paper.orders))
    base = {"orderId": oid, "symbol": "496080", "side": "BUY", "quantity": 3, "price": 26105}
    e2 = Order.model_validate({**base, "status": "PARTIAL_FILLED",
                               "execution": {"filledQuantity": 2, "filledAmount": 52210, "commission": 8}})
    e1 = Order.model_validate({**base, "status": "PARTIAL_FILLED",
                               "execution": {"filledQuantity": 1, "filledAmount": 26105, "commission": 4}})
    for e in (e2, e1, e2):
        await h.ex.on_order_update(e)
    assert h.ledger.position("496080").qty == 2


async def test_unknown_status_halts_buys(h):
    iid = h.intent()
    await h.ex.submit(h.approved(iid))
    oid = next(iter(h.paper.orders))
    await h.ex.on_order_update(Order.model_validate(
        {"orderId": oid, "symbol": "496080", "side": "BUY", "status": "WEIRD_NEW"}))
    assert h.halts[-1][0] is HaltState.HALT_BUY
    assert h.alerts("UNKNOWN_STATUS") == 1


async def test_resync_after_missed_events(h):
    iid = h.intent(qty=3)
    await h.ex.submit(h.approved(iid, qty=3))
    h.paper.listeners.clear()  # WS 끊김: 이벤트 유실
    h.paper.on_trade("496080", 26_000, 3)
    assert h.ledger.position("496080").qty == 0
    await h.ex.sync()
    assert h.state(iid) is IntentState.FILLED and h.ledger.position("496080").qty == 3
    assert h.ledger.strategy_cash() == h.paper.cash


async def test_open_buy_reservation(h):
    iid = h.intent(qty=2)
    await h.ex.submit(h.approved(iid))
    assert h.ex.open_buy_reservation_krw(Decimal("0.00015")) == 52_210 + 8
    h.paper.on_trade("496080", 26_000, 1)
    await h.drain()
    assert h.ex.open_buy_reservation_krw(Decimal("0.00015")) == 26_105 + 4


# ---------------------------------------------------------------- 승인 모드


def queue(h, result_fn):
    async def reevaluate(row):
        return result_fn(row)

    return ApprovalQueue(h.ex, reevaluate, now=h.clock)


async def test_approval_flow_revalidates_and_submits(h):
    iid = h.intent()
    first = h.approved(iid)
    calls = []

    def fresh(row):
        calls.append(row["intent_id"])
        now = h.clock()
        return evaluate(buy_req(intent_id=row["intent_id"]),
                        ctx(now=now, price_at=now, dossier=DossierRef(7, "496080", "BUY", now)), RISK)

    q = queue(h, fresh)
    q.request(first, "{}")
    assert [r["intent_id"] for r in q.pending()] == [iid]
    h.clock.t += timedelta(minutes=3)  # 처음 ApprovedOrder는 만료됐지만 승인 시 재평가로 새로 발급
    assert await q.approve(iid[:8], by="cli") is IntentState.ACCEPTED
    assert calls == [iid] and len(h.paper.orders) == 1
    assert h.ex.intent(iid)["approved_by"] == "cli"


async def test_approval_expires_after_1510(h):
    iid = h.intent()
    q = queue(h, lambda row: None)
    q.request(h.approved(iid), "{}")
    h.clock.t = T0.replace(hour=15, minute=10, second=1)
    with pytest.raises(ApprovalError):
        q.grant(iid[:8], by="cli")
    assert h.state(iid) is IntentState.EXPIRED
    assert not h.paper.orders


async def test_approval_rejected_when_revalidation_fails(h):
    iid = h.intent()
    q = queue(h, lambda row: RiskResult(False, [Reject.KILL_SWITCH], {}, None))
    q.request(h.approved(iid), "{}")
    assert await q.approve(iid[:8]) is IntentState.REJECTED
    assert not h.paper.orders and h.alerts("APPROVAL_RISK_REJECTED") == 1


async def test_expire_overdue_and_reject(h):
    a, b = h.intent(), h.intent()
    q = queue(h, lambda row: None)
    q.request(h.approved(a), "{}")
    q.request(h.approved(b), "{}")
    q.reject(b[:8], by="cli")
    assert h.state(b) is IntentState.REJECTED
    h.clock.t = T0.replace(hour=15, minute=11)
    assert q.expire_overdue() == [a]


# ---------------------------------------------------------------- --force-signal


def test_force_signal_paper_only():
    d = force_signal(Mode.PAPER, symbol="496080", name="x", action="BUY", qty=1, limit_price=26_105, now=T0,
                     version="1.0.0")
    assert d.reason_codes == ["FORCE_SIGNAL"] and d.decision.value == "BUY"
    for mode in (Mode.APPROVE, Mode.AUTO, Mode.OBSERVE):
        with pytest.raises(ForceSignalNotAllowed):
            force_signal(mode, symbol="496080", name="x", action="BUY", qty=1, limit_price=26_105, now=T0,
                         version="1.0.0")


# ---------------------------------------------------------------- 실거래 전 보완 (LIVE_READINESS 4절)


async def test_cancel_rejected_without_parent_field_restores_state(h):
    """토스 응답에는 원주문 필드가 없다 → 취소 요청 때 기록한 원주문으로 재조회해 상태를 되돌린다."""
    iid = h.intent(qty=2)
    await h.ex.submit(h.approved(iid))
    oid = next(iter(h.paper.orders))
    h.paper.cancel_order = _reject_cancel_with_ack(h)  # 취소 접수 응답만 오고 실제로는 거부되는 상황
    await h.ex.cancel_intent(iid)
    assert h.state(iid) is IntentState.CANCELING
    cancel_id = h.ledger.conn.execute(
        "SELECT order_id FROM broker_orders WHERE parent_order_id=?", (oid,)).fetchone()[0]
    await h.ex.on_order_update(Order.model_validate(
        {"orderId": cancel_id, "symbol": "496080", "side": "BUY", "status": "CANCEL_REJECTED"}))
    assert h.state(iid) is IntentState.ACCEPTED
    assert h.alerts("CANCEL_REJECTED") == 1


def _reject_cancel_with_ack(h):
    from toss_trader.models import OrderAck

    async def cancel(order_id):
        return OrderAck(orderId="C-" + order_id)  # 원주문은 그대로 PENDING

    return cancel


async def test_cancel_api_failure_restores_state(h):
    from toss_trader.broker import ApiError

    iid = h.intent(qty=2)
    await h.ex.submit(h.approved(iid))

    async def fail(order_id):
        raise ApiError(422, "order-not-cancelable", "x")

    h.paper.cancel_order = fail
    await h.ex.cancel_intent(iid)
    assert h.state(iid) is IntentState.ACCEPTED and h.alerts("CANCEL_FAILED") == 1


async def test_event_before_cancel_ack_still_links_parent(h):
    iid = h.intent(qty=2)
    await h.ex.submit(h.approved(iid))
    oid = next(iter(h.paper.orders))
    from toss_trader.models import OrderAck

    async def cancel(order_id):
        # 취소 응답보다 취소 레코드 이벤트가 먼저 도착
        await h.ex.on_order_update(Order.model_validate(
            {"orderId": "C-early", "symbol": "496080", "side": "BUY", "status": "PENDING_CANCEL"}))
        return OrderAck(orderId="C-early")

    h.paper.cancel_order = cancel
    await h.ex.cancel_intent(iid)
    row = h.ledger.conn.execute("SELECT intent_id, parent_order_id FROM broker_orders WHERE order_id='C-early'").fetchone()
    assert row == (iid, oid)


async def test_no_resend_after_8_minutes(tmp_path):
    h = Harness(tmp_path)
    port = AlwaysUnknown(h.paper, h.clock, jump=timedelta(minutes=8, seconds=1))
    h.ex.port = port
    iid = h.intent()
    assert await h.ex.submit(h.approved(iid)) is IntentState.ACCEPTED  # 조회 매칭으로 연결
    assert port.calls == 1  # 8분이 지나 같은 키로 다시 보내지 않음


async def test_resend_within_8_minutes(tmp_path):
    h = Harness(tmp_path)
    h.paper.lose_next_ack = True  # 접수 직후 응답 유실 → 즉시 재요청(8분 안)은 같은 주문을 돌려받는다
    iid = h.intent()
    assert await h.ex.submit(h.approved(iid)) is IntentState.ACCEPTED
    assert len(h.paper.orders) == 1
