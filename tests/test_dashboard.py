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


# ---------------------------------------------------------------- 이벤트 일정 만료 경고


def _events_file(base, updated):
    (base / "config" / "events.toml").write_text(f"updated = {updated}\n", encoding="utf-8")


def test_snapshot_warns_before_events_file_expires(demo):
    config, base = demo
    ledger = Ledger.open(config.app.paths.db_path)
    fresh = snapshot(config, ledger, NOW, base / "config")["events"]["file"]  # 예시 데이터: 5일 전 갱신
    assert fresh["level"] == "ok" and fresh["days_left"] == 40

    _events_file(base, "2026-09-30")  # 45일 → 2026-11-14까지. 오늘(11/3)은 11일 전
    ev = snapshot(config, ledger, NOW, base / "config")["events"]
    assert ev["file"]["level"] == "expiring" and ev["file"]["days_left"] == 11 and ev["file"]["expires_on"] == "2026-11-14"
    assert "11일 뒤(2026-11-14) 만료" in ev["file"]["message"] and ev["blocked"] is False  # 아직 매수는 막히지 않음

    _events_file(base, "2026-09-01")  # 이미 만료
    ev = snapshot(config, ledger, NOW, base / "config")["events"]
    assert ev["blocked"] is None and ev["stale"] is True
    assert ev["file"]["level"] == "expired" and "이벤트 일정 파일이 오래돼 신규 매수가 막혀 있습니다" in ev["file"]["message"]

    (base / "config" / "events.toml").unlink()
    ev = snapshot(config, ledger, NOW, base / "config")["events"]
    assert ev["file"]["level"] == "invalid" and ev["blocked"] is None


def test_page_shows_events_warning_and_capital_card(server):
    srv, _, _ = server
    html = req(srv, "GET", "/")[1]
    for needle in ("이벤트 일정 파일이 오래돼 신규 매수가 막혀 있습니다", "만료됩니다", 'id="cap-dialog"', "운용 자금 늘리기",
                   "변경 확정", 'data-keep'):
        assert needle in html, needle
    assert "confirm(" not in html.split("// ---------- 운용 자금")[1].split("// ---------- 갱신")[0]  # 화면 안 대화상자만 쓴다


# ---------------------------------------------------------------- 다시 켜기: 포트 응답으로 판단, 두 번 뜨지 않음


def test_ping_and_probe(server):
    from toss_trader.dashboard.server import probe

    srv, _, _ = server
    port = srv.server_address[1]
    assert srv.server_address[0] == "127.0.0.1"  # 이 PC에서만
    status, body = req(srv, "GET", "/api/ping")
    assert status == 200 and json.loads(body) == {"ok": True, "app": "toss-trader-dashboard"}
    assert probe(port) == "ours"
    assert probe(_free_port()) == "none"


def test_probe_detects_other_program_on_port():
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from toss_trader.dashboard.server import ensure_running, probe

    class Other(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"hello")

        def log_message(self, *a):
            return

    other = HTTPServer(("127.0.0.1", 0), Other)
    threading.Thread(target=other.serve_forever, daemon=True).start()
    try:
        port = other.server_address[1]
        assert probe(port) == "other"
        spawned, opened = [], []
        code, msg = ensure_running(port, spawn=lambda *a: spawned.append(a), opener=opened.append)
        assert code == 1 and "다른 프로그램" in msg and not spawned and not opened
    finally:
        other.shutdown()
        other.server_close()


def test_serve_does_not_start_twice(server, monkeypatch, capsys):
    """이미 떠 있으면(포트 응답) 새 서버를 만들지 않고 끝낸다 — 예약 작업이 1분마다 깨워도 하나만 돈다."""
    import toss_trader.dashboard.server as mod

    srv, _, config = server
    monkeypatch.setattr(mod, "build_server", lambda *a, **k: pytest.fail("두 번째 서버를 만들려 했다"))
    opened = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    assert mod.serve(config, port=srv.server_address[1], open_browser=False) == 0
    assert "이미 켜져 있습니다" in capsys.readouterr().out and not opened
    assert mod.serve(config, port=srv.server_address[1], open_browser=True) == 0
    assert opened == [f"http://127.0.0.1:{srv.server_address[1]}"]


def test_ensure_running_opens_browser_only_when_already_up(server):
    from toss_trader.dashboard.server import ensure_running

    srv, _, _ = server
    port = srv.server_address[1]
    spawned, opened = [], []
    code, msg = ensure_running(port, spawn=lambda *a: spawned.append(a), opener=opened.append)
    assert code == 0 and "이미 켜져 있습니다" in msg
    assert not spawned and opened == [f"http://127.0.0.1:{port}"]


def test_ensure_running_starts_server_then_opens_browser(demo):
    from toss_trader.dashboard.server import ensure_running, probe

    config, base = demo
    port = _free_port()
    started, opened = [], []

    def spawn(p, config_dir):  # 실제로는 창 없는 별도 프로세스. 여기서는 스레드로 같은 서버를 띄운다
        srv, _ = build_server(config, port=p, config_dir=config_dir)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        started.append(srv)

    try:
        code, msg = ensure_running(port, base / "config", spawn=spawn, opener=opened.append, sleep=lambda s: None)
        assert code == 0 and "새로 켰습니다" in msg and len(started) == 1
        assert opened == [f"http://127.0.0.1:{port}"] and probe(port) == "ours"
        # 한 번 더 눌러도 새로 띄우지 않는다
        assert ensure_running(port, base / "config", spawn=spawn, opener=opened.append)[0] == 0 and len(started) == 1
    finally:
        for s in started:
            s.shutdown()
            s.server_close()


def test_ensure_running_reports_when_server_never_comes_up():
    from toss_trader.dashboard.server import ensure_running

    opened = []
    code, msg = ensure_running(_free_port(), spawn=lambda *a: None, opener=opened.append, wait_sec=1, sleep=lambda s: None)
    assert code == 1 and "뜨지 않았습니다" in msg and not opened


@pytest.mark.skipif(sys.platform == "win32", reason="프로세스 정리에 pgrep을 쓴다")
def test_background_process_survives_and_serves(demo, tmp_path):
    """바로가기가 쓰는 실제 경로: 창 없는 별도 프로세스로 띄우고, 띄운 쪽이 끝나도 서버는 계속 돈다."""
    import os
    import signal
    import subprocess

    from toss_trader.dashboard.server import ensure_running, probe

    config, base = demo
    port = _free_port()
    env_dir = base  # 설정 파일이 없으면 기본값. base_dir는 현재 폴더 기준이라 임시 폴더에서 실행한다
    code = ("import sys; from pathlib import Path; from toss_trader.dashboard.server import ensure_running; "
            f"print(ensure_running({port}, Path('config'), open_browser=False))")
    out = subprocess.run([sys.executable, "-c", code], cwd=env_dir, capture_output=True, text=True, timeout=60)
    try:
        assert "새로 켰습니다" in out.stdout, out.stdout + out.stderr
        assert probe(port) == "ours"  # 띄운 프로세스는 이미 끝났는데 서버는 살아 있다
        again = subprocess.run([sys.executable, "-c", code], cwd=env_dir, capture_output=True, text=True, timeout=60)
        assert "이미 켜져 있습니다" in again.stdout
    finally:
        pids = subprocess.run(["pgrep", "-f", f"toss_trader.control --config-dir config dashboard --port {port}"],
                              capture_output=True, text=True).stdout.split()
        for pid in pids:
            os.kill(int(pid), signal.SIGTERM)
    assert len(pids) == 1  # 두 번 눌러도 서버는 하나
