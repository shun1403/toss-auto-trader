import itertools
import time
from email.utils import formatdate
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from test_check import kr_day
from toss_trader.control import main
from toss_trader.ledger import Ledger

KST = ZoneInfo("Asia/Seoul")
BASE = "https://openapi.tossinvest.test"


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    d = tmp_path / "config"
    d.mkdir()
    (d / "app.toml").write_text(
        f'mode = "paper"\n[paths]\nbase_dir = \'{tmp_path.as_posix()}\'\nsecrets_file = \'{(tmp_path / "s.env").as_posix()}\'\n'
        f'[api]\nbase_url = "{BASE}"\n', encoding="utf-8")
    (tmp_path / "s.env").write_text("TOSS_CLIENT_ID=cid\nTOSS_CLIENT_SECRET=sec-ret-value\nTOSS_ACCOUNT_SEQ=17\n",
                                    encoding="utf-8")
    monkeypatch.delenv("TOSS_TRADER_SECRETS_FILE", raising=False)
    return d, tmp_path


def run(cfg, *args):
    return main(["--config-dir", str(cfg[0]), *args])


def ledger(cfg):
    return Ledger.open(cfg[1] / "state" / "trader.sqlite3")


def mock_api(mock, open_orders):
    n = itertools.count(1)
    mock.post(f"{BASE}/oauth2/token").mock(
        side_effect=lambda r: httpx.Response(200, json={"access_token": f"tok{next(n)}", "expires_in": 86400}))
    mock.get(f"{BASE}/api/v1/orders").mock(return_value=httpx.Response(200, json={"result": open_orders}))
    return mock.post(url__regex=rf"{BASE}/api/v1/orders/.+/cancel").mock(
        return_value=httpx.Response(200, json={"result": {"orderId": "C1"}}))


def test_status_works_without_trader(cfg, capsys):
    assert run(cfg, "status") == 0
    out = capsys.readouterr().out
    assert "모드: paper" in out and "전략 현금: 100,000원" in out and "킬 스위치: 해제" in out
    assert "sec-ret-value" not in out


def test_stop_activates_kill_and_cancels_live_open_orders(cfg, capsys):
    with respx.mock() as mock:
        cancel = mock_api(mock, [{"orderId": "O1", "symbol": "496080", "side": "BUY", "quantity": 1,
                                  "price": 26000, "status": "PENDING"}])
        assert run(cfg, "stop") == 0
    assert cancel.call_count == 1
    out = capsys.readouterr().out
    assert "킬 스위치 활성" in out and "O1" in out
    assert (cfg[1] / "state" / "KILL").exists()
    lg = ledger(cfg)
    assert lg.get_state("halt_state") == "HALT_ALL" and lg.get_state("cancel_all_requested")
    assert "tok" not in out


def test_stop_without_secrets_still_kills(cfg, capsys):
    (cfg[1] / "s.env").unlink()
    assert run(cfg, "stop") == 1
    assert (cfg[1] / "state" / "KILL").exists()
    assert "토스 앱" in capsys.readouterr().out


def test_resume_requires_confirm(cfg):
    with respx.mock(assert_all_called=False) as mock:
        mock_api(mock, [])
        run(cfg, "stop")
    assert run(cfg, "resume") == 2
    assert (cfg[1] / "state" / "KILL").exists()
    assert run(cfg, "resume", "--confirm") == 0
    assert not (cfg[1] / "state" / "KILL").exists()
    assert ledger(cfg).get_state("halt_state") == "NONE"


def test_mode_switch_rejects_auto(cfg, capsys):
    assert run(cfg, "mode", "approve") == 0
    assert ledger(cfg).get_state("mode") == "approve"
    assert run(cfg, "mode", "auto") == 2
    assert run(cfg, "mode", "yolo") == 2
    run(cfg, "status")
    assert "모드: approve" in capsys.readouterr().out


def test_pending_approve_reject(cfg, capsys, monkeypatch):
    from toss_trader.execution import Executor, IntentState

    lg = ledger(cfg)
    lg.ensure_initial(100_000)
    ex = Executor(lg, port=None, now=lambda: datetime.now(KST))
    a = ex.create_intent(symbol="496080", side="BUY", qty=2, limit_price=26_105, dossier_id=None)
    b = ex.create_intent(symbol="496080", side="BUY", qty=1, limit_price=26_105, dossier_id=None)
    ex.set_state(a, IntentState.AWAITING_USER)
    ex.set_state(b, IntentState.AWAITING_USER)
    monkeypatch.setattr("toss_trader.approval.ApprovalQueue._expired", lambda self, row: False)
    assert run(cfg, "pending") == 0
    assert a[:8] in capsys.readouterr().out
    assert run(cfg, "approve", a[:8]) == 0
    assert run(cfg, "reject", b[:8]) == 0
    assert ex.intent(a)["state"] == "USER_APPROVED" and ex.intent(a)["approved_by"] == "cli"
    assert ex.intent(b)["state"] == "REJECTED"
    assert run(cfg, "approve", "zzzz") == 1


def test_classify_and_evidence(cfg, capsys):
    lg = ledger(cfg)
    lg.ensure_initial(100_000)
    qid = lg.quarantine_deposit(1_200, "분배금?")
    assert run(cfg, "classify", str(qid), "dividend") == 0
    assert "101,200원" in capsys.readouterr().out
    assert run(cfg, "classify", str(qid), "ignore") == 1
    ev = cfg[1] / "reports" / "evidence"
    ev.mkdir(parents=True)
    (ev / "20261103.md").write_text("[근거 카드] test", encoding="utf-8")
    assert run(cfg, "evidence", "2026-11-03") == 0
    assert "[근거 카드] test" in capsys.readouterr().out
    assert run(cfg, "evidence", "2026-11-04") == 1


async def test_path_check_places_far_limit_and_cancels(cfg, capsys):
    from toss_trader.config import load_config
    from toss_trader.control import path_check

    d, tmp = cfg
    (d / "app.toml").write_text((d / "app.toml").read_text(encoding="utf-8").replace('mode = "paper"',
                                'mode = "approve"\nlive_trading = true'), encoding="utf-8")
    (d / "events.toml").write_text("updated = 2026-10-25\n", encoding="utf-8")
    (tmp / "state").mkdir(exist_ok=True)
    (tmp / "state" / "LIVE_ARMED").write_text("armed", encoding="utf-8")
    config = load_config(d)
    now = datetime(2026, 11, 3, 10, 30, tzinfo=KST)
    state = {"status": "PENDING"}
    order_json = lambda: {"orderId": "O9", "symbol": "496080", "side": "BUY", "quantity": 1, "price": 18_275,
                          "status": state["status"], "orderedAt": now.isoformat()}

    def cancel(_req):
        state["status"] = "CANCELED"
        return httpx.Response(200, json={"result": {"orderId": "C9"}})

    with respx.mock() as mock:
        n = itertools.count(1)
        mock.post(f"{BASE}/oauth2/token").mock(
            side_effect=lambda r: httpx.Response(200, json={"access_token": f"tok{next(n)}", "expires_in": 86400}))
        mock.get(f"{BASE}/api/v1/prices").mock(side_effect=lambda r: httpx.Response(
            200, headers={"Date": formatdate(time.time(), usegmt=True)},  # 서버 시각 → 시계 오차 0
            json={"result": [{"symbol": "496080", "price": 26100, "timestamp": now.isoformat()}]}))
        mock.get(f"{BASE}/api/v1/price-limits").mock(return_value=httpx.Response(200, json={"result": {
            "upperLimit": 33930, "lowerLimit": 18272}}))
        mock.get(f"{BASE}/api/v1/stocks").mock(return_value=httpx.Response(200, json={"result": [
            {"symbol": "496080", "name": "TIGER 코리아밸류업", "securityType": "ETF"}]}))
        mock.get(f"{BASE}/api/v1/stocks/496080/warnings").mock(return_value=httpx.Response(200, json={"result": []}))
        mock.get(f"{BASE}/api/v1/commissions").mock(return_value=httpx.Response(200, json={"result": {
            "commissionRate": "0.00015"}}))
        mock.get(f"{BASE}/api/v1/market-calendar/KR").mock(return_value=httpx.Response(200, json={"result": {
            "previousBusinessDay": kr_day("2026-11-02"), "today": kr_day("2026-11-03"),
            "nextBusinessDay": kr_day("2026-11-04")}}))
        mock.get(f"{BASE}/api/v1/buying-power").mock(return_value=httpx.Response(200, json={"result": {
            "cashBuyingPower": 100000}}))
        mock.get(f"{BASE}/api/v1/holdings").mock(return_value=httpx.Response(200, json={"result": []}))
        place = mock.post(f"{BASE}/api/v1/orders").mock(return_value=httpx.Response(200, json={"result": {
            "orderId": "O9", "clientOrderId": "x"}}))
        mock.get(f"{BASE}/api/v1/orders/O9").mock(side_effect=lambda r: httpx.Response(200, json={"result": order_json()}))
        mock.post(f"{BASE}/api/v1/orders/O9/cancel").mock(side_effect=cancel)
        mock.get(f"{BASE}/api/v1/orders").mock(side_effect=lambda r: httpx.Response(200, json={"result": (
            [order_json()] if (r.url.params.get("status") == "OPEN") == (state["status"] == "PENDING") else [])}))
        code = await path_check(config, now=lambda: now, confirm=lambda t: True, config_dir=d)
    out = capsys.readouterr().out
    assert code == 0, out
    import json as _j
    body = _j.loads(place.calls[0].request.content)
    assert body["quantity"] == "1" and body["price"] == "18275"  # 하한가를 호가 단위로 올림
    assert "취소 후 상태: CANCELED" in out and "대사: OK" in out


async def test_path_check_refuses_without_live_flags(cfg, capsys):
    from toss_trader.config import load_config
    from toss_trader.control import path_check

    assert await path_check(load_config(cfg[0]), confirm=lambda t: True) == 2
