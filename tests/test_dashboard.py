import http.client
import json
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.demo_dashboard import seed  # noqa: E402

from toss_trader.dashboard.data import snapshot  # noqa: E402
from toss_trader.dashboard.server import build_server  # noqa: E402
from toss_trader.ledger import Ledger  # noqa: E402

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 11, 3, 15, 3, tzinfo=KST)


@pytest.fixture
def demo(tmp_path):
    config = seed(tmp_path, NOW)
    return config, tmp_path


@pytest.fixture
def server(demo):
    config, base = demo
    srv, token = build_server(config, port=_free_port(), config_dir=base / "config", now=lambda: NOW)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv, token, config
    srv.shutdown()
    srv.server_close()


def _free_port():
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def req(srv, method, path, body=None, headers=None, host=None):
    port = srv.server_address[1]
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    h = {"Host": host or f"127.0.0.1:{port}", **(headers or {})}
    data = json.dumps(body).encode() if body is not None else None
    if data:
        h["Content-Type"] = "application/json"
    c.request(method, path, body=data, headers=h)
    r = c.getresponse()
    return r.status, r.read().decode()


def test_snapshot_contents(demo):
    config, base = demo
    ledger = Ledger.open(config.app.paths.db_path)
    s = snapshot(config, ledger, NOW, base / "config")
    assert s["mode"] == "paper" and s["halt_state"] == "NONE" and not s["kill_active"]
    assert s["money"]["strategy_cash"] == 23_548 and s["positions"][0]["qty"] == 3
    assert s["money"]["equity"] == s["equity_series"][-1]["equity"]
    assert s["dossier"]["decision"] == "HOLD" and [l["key"] for l in s["dossier"]["layers"]] == ["L1", "L2", "L3", "V1", "V2", "V3"]
    assert {i["kind"]: i["status"] for i in s["insights"]} == {"news": "OK", "market": "OK", "forecast": "OK"}
    assert len(s["pending_approvals"]) == 1 and s["pending_approvals"][0]["deadline"].startswith("2026-11-03T15:10")
    assert s["events"]["next"][1] == "FOMC_RESULT"
    text = json.dumps(s, ensure_ascii=False)
    assert "accountSeq" not in text and "token" not in text.lower()


def test_page_and_snapshot_served_with_token(server):
    srv, token, _ = server
    status, html = req(srv, "GET", "/")
    assert status == 200 and token in html and "__CSRF_TOKEN__" not in html
    status, body = req(srv, "GET", "/api/snapshot")
    assert status == 200 and json.loads(body)["symbol"] == "496080"


def test_foreign_host_rejected(server):
    srv, token, _ = server
    assert req(srv, "GET", "/api/snapshot", host="evil.example:80")[0] == 403
    assert req(srv, "POST", "/api/action/stop", {}, {"X-CSRF-Token": token, "Origin": "http://evil.example"})[0] == 403


def test_action_requires_token(server):
    srv, token, config = server
    assert req(srv, "POST", "/api/action/stop", {})[0] == 403
    assert req(srv, "POST", "/api/action/stop", {}, {"X-CSRF-Token": "wrong"})[0] == 403
    assert not config.app.paths.kill_file.exists()


def test_stop_resume_mode_approve_via_dashboard(server):
    srv, token, config = server
    h = {"X-CSRF-Token": token}
    status, body = req(srv, "POST", "/api/action/stop", {}, h)
    assert status == 200 and config.app.paths.kill_file.exists()
    assert req(srv, "POST", "/api/action/resume", {"confirm": "nope"}, h)[0] == 400
    assert req(srv, "POST", "/api/action/resume", {"confirm": "RESUME"}, h)[0] == 200
    assert not config.app.paths.kill_file.exists()
    assert req(srv, "POST", "/api/action/mode", {"mode": "auto"}, h)[0] == 400
    assert req(srv, "POST", "/api/action/mode", {"mode": "approve"}, h)[0] == 200
    snap = json.loads(req(srv, "GET", "/api/snapshot")[1])
    assert snap["mode"] == "approve"
    pid = snap["pending_approvals"][0]["id"]
    status, body = req(srv, "POST", "/api/action/approve", {"id": pid}, h)
    assert status == 200, body
    ledger = Ledger.open(config.app.paths.db_path)
    row = ledger.conn.execute("SELECT state, approved_by FROM order_intents WHERE intent_id LIKE ?", (pid + "%",)).fetchone()
    assert row == ("USER_APPROVED", "dashboard")


def test_classify_via_dashboard(server):
    srv, token, config = server
    ledger = Ledger.open(config.app.paths.db_path)
    qid = ledger.quarantine_deposit(1_000, "x")
    assert req(srv, "POST", "/api/action/classify", {"id": qid, "kind": "dividend"}, {"X-CSRF-Token": token})[0] == 200
    assert ledger.unclassified_quarantine() == []


def test_snapshot_schedule_and_decide_now_window(demo):
    config, base = demo
    ledger = Ledger.open(config.app.paths.db_path)
    s = snapshot(config, ledger, NOW, base / "config")  # 15:03
    assert s["schedule"]["next"] is None and s["schedule"]["first"] == "09:15" and s["schedule"]["every_min"] == 15
    assert s["schedule"]["decide_now_open"] is True  # 15:10 마감 전
    s2 = snapshot(config, ledger, NOW.replace(hour=10, minute=7), base / "config")
    assert s2["schedule"]["next"].startswith("2026-11-03T10:15")
    s3 = snapshot(config, ledger, NOW.replace(hour=16), base / "config")
    assert s3["schedule"]["decide_now_open"] is False


def test_decide_now_action_sets_request(server):
    srv, token, config = server
    status, body = req(srv, "POST", "/api/action/decide_now", {}, {"X-CSRF-Token": token})
    assert status == 200, body
    ledger = Ledger.open(config.app.paths.db_path)
    assert ledger.get_state("decide_now_requested") == NOW.isoformat()


def test_profiles_in_snapshot_and_action(server, demo):
    srv, token, config = server
    snap = json.loads(req(srv, "GET", "/api/snapshot")[1])
    assert [p["key"] for p in snap["profiles"]["items"]] == ["stable", "aggressive", "hold", "kelly"]
    assert snap["profiles"]["current"] == "stable" and not snap["profiles"]["pending"]
    h = {"X-CSRF-Token": token}
    assert req(srv, "POST", "/api/action/profile", {"name": "yolo"}, h)[0] == 400
    status, body = req(srv, "POST", "/api/action/profile", {"name": "hold"}, h)
    assert status == 200, body
    assert json.loads(req(srv, "GET", "/api/snapshot")[1])["profiles"]["pending"] is True
    assert req(srv, "POST", "/api/action/mode", {"mode": "approve"}, h)[0] == 200
    assert req(srv, "POST", "/api/action/profile", {"name": "stable"}, h)[0] == 400


def test_holdings_card_data(demo):
    config, base = demo
    ledger = Ledger.open(config.app.paths.db_path)
    [h] = snapshot(config, ledger, NOW, base / "config")["holdings"]
    assert (h["symbol"], h["name"], h["qty"], h["price"]) == ("496080", "TIGER 코리아밸류업", 3, 26_100)
    assert h["value"] == 78_300 and h["pnl"] == 78_300 - h["cost_basis"]
    assert h["pnl_pct"] == round(h["pnl"] / h["cost_basis"] * 100, 2)
    assert h["opened_at"] and h["days"] >= 1
    assert "코리아 밸류업 지수" in h["about"] and h["index"] == "코리아 밸류업 지수"
    assert h["exit_rule"].startswith("3% 손절")  # 설정 파일이 없으면 기본(안정형)
    assert "비과세" in h["tax"]


def test_holdings_exit_rule_follows_current_profile(demo):
    import shutil

    config, base = demo
    root = Path(__file__).resolve().parents[1] / "config"
    for f in ("risk", "strategy", "app", "news"):
        shutil.copy(root / f"{f}.example.toml", base / "config" / f"{f}.example.toml")
    from toss_trader.profiles import apply_profile

    apply_profile(base / "config", "hold")
    ledger = Ledger.open(config.app.paths.db_path)
    [h] = snapshot(config, ledger, NOW, base / "config")["holdings"]
    assert h["exit_rule"].startswith("전략으로는 팔지 않음")


def test_sell_now_and_resume_actions(server):
    srv, token, config = server
    h = {"X-CSRF-Token": token}
    status, body = req(srv, "POST", "/api/action/sell_now", {"pause": True}, h)
    assert status == 200, body
    ledger = Ledger.open(config.app.paths.db_path)
    assert json.loads(ledger.get_state("sell_now_requested"))["pause"] is True
    ledger.set_state("buy_paused", "1")
    assert json.loads(req(srv, "GET", "/api/snapshot")[1])["buy_paused"] is True
    assert req(srv, "POST", "/api/action/resume_buys", {}, h)[0] == 200
    assert json.loads(req(srv, "GET", "/api/snapshot")[1])["buy_paused"] is False
