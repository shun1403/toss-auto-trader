import itertools
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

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
