import itertools
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from toss_trader.auth import TokenCache
from toss_trader.broker import ApiError, TossClient, UnknownOutcomeError
from toss_trader.config import Mode
from toss_trader.live_broker import LiveOrderAdapter, LiveTradingDisabled, transmission_allowed

KST = ZoneInfo("Asia/Seoul")
PAYLOAD = {"clientOrderId": "t261103-abcdef12-1", "symbol": "496080", "side": "BUY", "orderType": "LIMIT",
           "quantity": 2, "price": 26105, "timeInForce": "DAY"}


@pytest.fixture
async def client(tmp_path, clock, base_url):
    http = httpx.AsyncClient(base_url=base_url)
    cache = TokenCache(tmp_path / "token.json", "cid", "csecret", http, now=clock)
    yield TossClient(http=http, token_cache=cache, account_seq=17, clock=clock, wall_clock=clock, sleep=clock.sleep,
                     now_kst=lambda: datetime(2026, 11, 3, 10, 0, tzinfo=KST), jitter=lambda: 0.0)
    await http.aclose()


def mock_token(mock, base_url):
    n = itertools.count(1)
    mock.post(f"{base_url}/oauth2/token").mock(
        side_effect=lambda r: httpx.Response(200, json={"access_token": f"t{next(n)}", "expires_in": 86400}))


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("armed", [False, True])
@pytest.mark.parametrize("mode", list(Mode))
async def test_sixteen_combinations_only_two_transmit(client, base_url, tmp_path, live, armed, mode):
    armed_file = tmp_path / "LIVE_ARMED"
    if armed:
        armed_file.write_text("armed", encoding="utf-8")
    adapter = LiveOrderAdapter(client, live_trading=live, armed_file=armed_file, mode=lambda: mode)
    expect = live and armed and mode in (Mode.APPROVE, Mode.AUTO)
    assert transmission_allowed(live, armed_file, mode) is expect
    with respx.mock(assert_all_called=False) as mock:
        mock_token(mock, base_url)
        route = mock.post(f"{base_url}/api/v1/orders").mock(
            return_value=httpx.Response(200, json={"result": {"orderId": "O1", "clientOrderId": PAYLOAD["clientOrderId"]}}))
        if expect:
            ack = await adapter.place_order(PAYLOAD)
            assert ack.order_id == "O1"
            assert route.call_count == 1
        else:
            with pytest.raises(LiveTradingDisabled):
                await adapter.place_order(PAYLOAD)
            assert route.call_count == 0


def test_combination_count():
    from pathlib import Path

    sent = 0
    for live, armed, mode in itertools.product([False, True], [False, True], list(Mode)):
        f = Path("/nonexistent-armed") if not armed else Path(__file__)
        sent += transmission_allowed(live, f, mode)
    assert sent == 2


def armed_adapter(client, tmp_path):
    f = tmp_path / "LIVE_ARMED"
    f.write_text("x", encoding="utf-8")
    return LiveOrderAdapter(client, live_trading=True, armed_file=f, mode=lambda: Mode.APPROVE)


async def test_payload_snapshot_and_headers(client, base_url, tmp_path):
    adapter = armed_adapter(client, tmp_path)
    with respx.mock() as mock:
        mock_token(mock, base_url)
        route = mock.post(f"{base_url}/api/v1/orders").mock(
            return_value=httpx.Response(200, json={"result": {"orderId": "O1", "clientOrderId": "x"}}))
        await adapter.place_order(PAYLOAD)
    req = route.calls[0].request
    assert json.loads(req.content) == {
        "clientOrderId": "t261103-abcdef12-1", "symbol": "496080", "side": "BUY", "orderType": "LIMIT",
        "quantity": "2", "price": "26105", "timeInForce": "DAY",  # 스펙: decimal 문자열
    }
    assert req.headers["x-tossinvest-account"] == "17"


@pytest.mark.parametrize("bad", [
    {"orderType": "MAR" + "KET"}, {"quantity": 0}, {"quantity": 1.5}, {"timeInForce": "GTC"},
    {"clientOrderId": "x" * 37}, {"clientOrderId": "bad id!"}, {"extra": 1},
])
async def test_invalid_payload_never_sent(client, base_url, tmp_path, bad):
    adapter = armed_adapter(client, tmp_path)
    with respx.mock(assert_all_called=False) as mock:
        mock_token(mock, base_url)
        route = mock.post(f"{base_url}/api/v1/orders")
        with pytest.raises(ValueError):
            await adapter.place_order({**PAYLOAD, **bad})
        assert route.call_count == 0


async def test_order_create_is_never_retried(client, base_url, tmp_path):
    adapter = armed_adapter(client, tmp_path)
    with respx.mock() as mock:
        mock_token(mock, base_url)
        route = mock.post(f"{base_url}/api/v1/orders").mock(return_value=httpx.Response(503))
        with pytest.raises(UnknownOutcomeError):
            await adapter.place_order(PAYLOAD)
        assert route.call_count == 1


@pytest.mark.parametrize("code", ["insufficient-buying-power", "stock-restricted", "price-out-of-range",
                                  "order-hours-closed", "idempotency-key-conflict"])
async def test_422_codes_surface_as_api_error(client, base_url, tmp_path, code):
    adapter = armed_adapter(client, tmp_path)
    with respx.mock() as mock:
        mock_token(mock, base_url)
        mock.post(f"{base_url}/api/v1/orders").mock(
            return_value=httpx.Response(422, json={"error": {"code": code, "message": "m", "requestId": "r"}}))
        with pytest.raises(ApiError) as exc:
            await adapter.place_order(PAYLOAD)
    assert exc.value.code == code and exc.value.status == 422


async def test_cancel_allowed_even_when_disarmed(client, base_url, tmp_path):
    adapter = LiveOrderAdapter(client, live_trading=False, armed_file=tmp_path / "none", mode=lambda: Mode.OBSERVE)
    with respx.mock() as mock:
        mock_token(mock, base_url)
        route = mock.post(f"{base_url}/api/v1/orders/O1/cancel").mock(
            return_value=httpx.Response(200, json={"result": {"orderId": "C1"}}))
        ack = await adapter.cancel_order("O1")
    assert ack.order_id == "C1" and route.call_count == 1


async def test_executor_rejects_with_alert_on_live_422(client, base_url, tmp_path):
    from toss_trader.execution import Executor, IntentState
    from toss_trader.ledger import Ledger
    from test_risk import RISK, DossierRef, buy_req, ctx
    from toss_trader.risk import evaluate

    now = datetime(2026, 11, 3, 15, 0, 5, tzinfo=KST)
    ledger = Ledger.open(tmp_path / "db.sqlite3")
    ledger.ensure_initial(100_000)
    ex = Executor(ledger, armed_adapter(client, tmp_path), now=lambda: now)
    iid = ex.create_intent(symbol="496080", side="BUY", qty=2, limit_price=26_105, dossier_id=None)
    order = evaluate(buy_req(intent_id=iid), ctx(now=now, price_at=now, dossier=DossierRef(7, "496080", "BUY", now)),
                     RISK).order
    with respx.mock() as mock:
        mock_token(mock, base_url)
        mock.post(f"{base_url}/api/v1/orders").mock(
            return_value=httpx.Response(422, json={"error": {"code": "insufficient-buying-power"}}))
        assert await ex.submit(order) is IntentState.REJECTED
    assert ledger.conn.execute("SELECT COUNT(*) FROM alerts WHERE code='ORDER_REJECTED'").fetchone()[0] == 1
