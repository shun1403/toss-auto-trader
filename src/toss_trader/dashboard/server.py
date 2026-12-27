"""로컬 대시보드 서버 (표준 라이브러리만 사용).

    uv run toss-trader dashboard        → http://127.0.0.1:8765

- 127.0.0.1에만 바인딩한다(같은 PC에서만 접속). 외출 중에는 텔레그램을 쓴다.
- 조작(긴급정지·재개·모드·승인·거절·입금 분류)은 POST + 서버 시작 시 만든 토큰 + Host 검사가 모두 맞아야 한다.
- 승인은 DB에 기록만 한다. 트레이더가 위험 게이트를 다시 돌린 뒤 제출한다(CLI·텔레그램과 동일).
- 운용 자금 늘리기·줄이기도 요청만 남긴다. 트레이더가 대사를 다시 한 뒤 원장에 적는다(대시보드는 원장을 고치지 않는다).
- 같은 포트로 두 번 뜨지 않는다: 시작 전에 포트 응답(`/api/ping`)을 보고, 이미 떠 있으면 새로 띄우지 않는다.
  `ensure_running`은 떠 있으면 브라우저만 열고, 꺼져 있으면 창 없이 띄운 뒤 브라우저를 연다(바탕화면 바로가기·dashboard.bat).
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
import sys
import threading
import time as _time
import urllib.error
import urllib.request
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from toss_trader.config import Config
from toss_trader.dashboard.data import snapshot
from toss_trader.ledger import Ledger
from toss_trader.logsetup import get_logger

log = get_logger(__name__)
KST = ZoneInfo("Asia/Seoul")
MAX_BODY = 4096
APP_ID = "toss-trader-dashboard"
HOST = "127.0.0.1"  # 이 PC에서만 접속. 다른 주소에 묶지 않는다
TRADER_ALIVE_SEC = 60  # 하트비트가 이보다 오래되면 트레이더가 요청을 처리하지 못한다고 본다


class DashboardActions:
    """대시보드 버튼 동작. CLI와 같은 규칙을 따른다."""

    def __init__(self, config: Config, ledger_factory, now=lambda: datetime.now(KST), cancel_live=None):
        self.cfg = config
        self._ledger = ledger_factory
        self.now = now
        self._cancel_live = cancel_live

    def run(self, action: str, body: dict[str, Any]) -> tuple[bool, str]:
        from toss_trader.approval import ApprovalError, ApprovalQueue
        from toss_trader.control import CLI_MODES, effective_mode
        from toss_trader.execution import Executor
        from toss_trader.kill_switch import KillSwitch
        from toss_trader.ledger import LedgerError

        ledger = self._ledger()
        try:
            ks = KillSwitch(ledger, self.cfg.app.paths.kill_file)
            if action == "stop":
                ks.activate("대시보드 긴급정지")
                ledger.set_state("cancel_all_requested", self.now().isoformat())
                msg = "긴급정지: 신규 주문 차단, 미체결 취소 요청."
                if self._cancel_live is not None:
                    threading.Thread(target=self._cancel_live, daemon=True).start()
                    msg += " 실계좌 미체결 취소를 시도합니다(결과는 알림으로)."
                return True, msg
            if action == "resume":
                if body.get("confirm") != "RESUME":
                    return False, "재개하려면 RESUME을 입력하세요."
                ks.resume(confirm=True)
                return True, "중지를 해제했습니다."
            if action == "mode":
                mode = body.get("mode")
                if mode not in CLI_MODES:
                    return False, "observe / paper / approve만 바꿀 수 있습니다(auto는 설정 파일로만)."
                ledger.set_state("mode", mode)
                ledger.log_event("INFO", "MODE_CHANGED", f"dashboard {mode}")
                return True, f"모드: {mode} (페이퍼↔실주문 전환은 트레이더 재시작 필요)"
            if action == "profile":
                from toss_trader.profiles import resolve

                try:
                    prof = resolve(str(body.get("name", "")))
                except KeyError as e:
                    return False, str(e)
                if effective_mode(self.cfg, ledger).value not in ("paper", "observe"):
                    return False, "실거래 모드에서는 바꿀 수 없습니다. 관리자 창에서 set_profile.py를 쓰세요."
                ledger.set_state("profile_requested", json.dumps({"profile": prof.key, "at": self.now().isoformat()}))
                ledger.log_event("INFO", "PROFILE_REQUESTED", prof.key)
                return True, f"{prof.label}(v{prof.version})로 바꿉니다. 트레이더가 다시 시작해서 10초쯤 뒤 반영됩니다."
            if action == "sell_now":
                if effective_mode(self.cfg, ledger).value == "observe":
                    return False, "관찰 모드에서는 주문하지 않습니다."
                pause = bool(body.get("pause"))
                ledger.set_state("sell_now_requested", json.dumps({"at": self.now().isoformat(), "pause": pause}))
                ledger.log_event("INFO", "SELL_NOW_REQUESTED", "pause" if pause else "")
                return True, "전량 매도를 요청했습니다. 몇 초 뒤 주문 내역에 나옵니다." + (" 이후 매수는 멈춥니다." if pause else "")
            if action == "resume_buys":
                ledger.set_state("buy_paused", None)
                ledger.log_event("INFO", "BUY_RESUMED", "dashboard")
                return True, "매수를 다시 시작합니다. 다음 판단 시각부터 적용됩니다."
            if action == "decide_now":
                ledger.set_state("decide_now_requested", self.now().isoformat())
                ledger.log_event("INFO", "DECIDE_NOW_REQUESTED", "dashboard")
                return True, "트레이더에 판단을 요청했습니다. 몇 초 뒤 근거 카드가 새로 나옵니다."
            if action in ("approve", "reject"):
                ex = Executor(ledger, port=None, now=self.now)  # type: ignore[arg-type]

                async def _no(_row):
                    raise RuntimeError

                q = ApprovalQueue(ex, _no, schedule=self.cfg.strategy.schedule, now=self.now)
                ident = str(body.get("id", ""))
                if len(ident) < 8:
                    return False, "주문 ID가 올바르지 않습니다."
                try:
                    iid = q.grant(ident, by="dashboard") if action == "approve" else q.reject(ident, by="dashboard")
                except ApprovalError as e:
                    return False, str(e)
                return True, (f"승인했습니다({iid[:8]}). 트레이더가 위험 게이트를 다시 확인한 뒤 제출합니다."
                              if action == "approve" else f"거절했습니다({iid[:8]}).")
            if action == "capital":
                return self.request_capital(body)[:2]
            if action == "classify":
                try:
                    ledger.classify(int(body.get("id")), body.get("kind"))  # type: ignore[arg-type]
                except (TypeError, ValueError, LedgerError) as e:
                    return False, f"분류 실패: {e}"
                return True, f"분류했습니다. 전략 현금 {ledger.strategy_cash():,}원"
            return False, "알 수 없는 동작"
        finally:
            ledger.close()


    def request_capital(self, body: dict[str, Any]) -> tuple[bool, str, str | None]:
        """운용 자금 늘리기·줄이기 요청을 남긴다. (성공 여부, 안내문, 요청 번호). 원장은 트레이더가 고친다."""
        from toss_trader import capital

        try:
            kind, amount = capital.validate_amount(body.get("kind"), body.get("amount"))
        except capital.CapitalRequestError as e:
            return False, str(e), None
        ledger = self._ledger()
        try:
            hb = ledger.get_state("heartbeat")
            if not hb or (self.now() - datetime.fromisoformat(hb)).total_seconds() > TRADER_ALIVE_SEC:
                return False, ("트레이더가 실행 중일 때만 운용 자금을 바꿀 수 있습니다(대사를 다시 한 뒤 적용합니다). "
                               "트레이더를 켠 뒤 다시 요청하세요."), None
            if ledger.get_state(capital.REQUEST_KEY):
                return False, "앞선 변경 요청을 처리하는 중입니다. 잠시 뒤 다시 요청하세요.", None
            req = capital.CapitalRequest(secrets.token_hex(4), kind, amount, self.now())
            ledger.set_state(capital.REQUEST_KEY, req.to_json())
            ledger.log_event("INFO", "CAPITAL_REQUESTED", f"{kind} {amount} id={req.id}")
            return True, "요청했습니다. 트레이더가 계좌를 확인한 뒤 몇 초 안에 결과를 알려 줍니다.", req.id
        finally:
            ledger.close()


def make_handler(config: Config, token: str, port: int, config_dir: Path, actions: DashboardActions):
    html_template = resources.files("toss_trader.dashboard").joinpath("static/index.html").read_text(encoding="utf-8")
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        server_version = APP_ID

        def log_message(self, fmt: str, *args: Any) -> None:  # 접근 로그는 남기지 않는다
            return

        def _host_ok(self) -> bool:
            if self.headers.get("Host") not in allowed_hosts:
                return False
            origin = self.headers.get("Origin")
            return origin is None or origin in {f"http://{h}" for h in allowed_hosts}

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                             "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, data: Any) -> None:
            self._send(status, json.dumps(data, ensure_ascii=False, default=str).encode(), "application/json; charset=utf-8")

        def do_GET(self) -> None:  # noqa: N802
            if not self._host_ok():
                return self._send(HTTPStatus.FORBIDDEN, b"forbidden", "text/plain")
            if self.path in ("/", "/index.html"):
                return self._send(HTTPStatus.OK, html_template.replace("__CSRF_TOKEN__", token).encode(),
                                  "text/html; charset=utf-8")
            if self.path == "/api/ping":  # 이미 떠 있는지 확인하는 용도(DB를 열지 않는다)
                return self._json(HTTPStatus.OK, {"ok": True, "app": APP_ID})
            if self.path == "/api/snapshot":
                ledger = Ledger.open(config.app.paths.db_path)
                try:
                    ledger.ensure_initial(config.risk.initial_capital_krw)
                    return self._json(HTTPStatus.OK, snapshot(config, ledger, actions.now(), config_dir))
                finally:
                    ledger.close()
            return self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

        def do_POST(self) -> None:  # noqa: N802
            if not self._host_ok() or not secrets.compare_digest(self.headers.get("X-CSRF-Token", ""), token):
                return self._json(HTTPStatus.FORBIDDEN, {"ok": False, "message": "허용되지 않은 요청"})
            if not self.path.startswith("/api/action/"):
                return self._json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "not found"})
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                return self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "message": "too large"})
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                return self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": "잘못된 요청"})
            action = self.path.rsplit("/", 1)[-1]
            body = body if isinstance(body, dict) else {}
            out: dict[str, Any] = {}
            if action == "capital":  # 화면이 결과를 요청 번호로 찾을 수 있게 번호를 함께 돌려준다
                ok, message, out["request_id"] = actions.request_capital(body)
            else:
                ok, message = actions.run(action, body)
            log.info("dashboard_action", action=self.path, ok=ok)
            return self._json(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {"ok": ok, "message": message, **out})

    return Handler


class _Server(ThreadingHTTPServer):
    # Windows에서는 SO_REUSEADDR이 있으면 같은 포트에 두 서버가 묶일 수 있다. 끄면 두 번째가 실패한다(다른 OS는 그대로).
    allow_reuse_address = os.name != "nt"


def build_server(config: Config, *, port: int = 8765, config_dir: Path = Path("config"), now=None,
                 cancel_live=None) -> tuple[ThreadingHTTPServer, str]:
    token = secrets.token_urlsafe(32)
    actions = DashboardActions(config, lambda: Ledger.open(config.app.paths.db_path),
                               now=now or (lambda: datetime.now(KST)), cancel_live=cancel_live)
    server = _Server((HOST, port), make_handler(config, token, port, config_dir, actions))
    return server, token


def probe(port: int = 8765, timeout: float = 1.5) -> str:
    """포트 응답으로 대시보드가 떠 있는지 본다: "ours"(우리 대시보드) | "other"(다른 프로그램) | "none"(응답 없음)."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 프록시 설정을 타지 않고 직접
        with opener.open(f"http://{HOST}:{port}/api/ping", timeout=timeout) as r:
            return "ours" if json.loads(r.read(200)).get("app") == APP_ID else "other"
    except urllib.error.HTTPError:
        return "other"  # 무언가 응답은 했다
    except (urllib.error.URLError, OSError):
        return "none"
    except ValueError:
        return "other"


def _spawn_background(port: int, config_dir: Path) -> None:
    """대시보드 서버를 창 없이, 이 프로세스(바로가기·배치 창)가 끝나도 계속 도는 별도 프로세스로 띄운다."""
    exe = Path(sys.executable)
    if os.name == "nt" and exe.name.lower() == "python.exe" and exe.with_name("pythonw.exe").exists():
        exe = exe.with_name("pythonw.exe")  # 콘솔 창 없는 실행 파일
    cmd = [str(exe), "-m", "toss_trader.control", "--config-dir", str(config_dir), "dashboard",
           "--port", str(port), "--no-browser"]
    kwargs: dict[str, Any] = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  close_fds=True)
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED | NEW_PROCESS_GROUP | NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(cmd, **kwargs)  # noqa: S603 - 고정된 자기 자신 실행


def ensure_running(port: int = 8765, config_dir: Path = Path("config"), *, open_browser: bool = True,
                   wait_sec: float = 20.0, spawn=_spawn_background, opener=None, sleep=_time.sleep) -> tuple[int, str]:
    """한 번의 동작으로 대시보드 열기. 떠 있으면 브라우저만 열고, 꺼져 있으면 창 없이 띄운 뒤 연다."""
    import webbrowser

    opener = opener or webbrowser.open
    url = f"http://{HOST}:{port}"
    state = probe(port)
    if state == "other":
        return 1, f"{port}번 포트를 다른 프로그램이 쓰고 있어 대시보드를 열 수 없습니다. 그 프로그램을 끄고 다시 실행하세요."
    started = False
    if state == "none":
        spawn(port, config_dir)
        started = True
        waited = 0.0
        while probe(port) != "ours":
            if waited >= wait_sec:
                return 1, (f"대시보드 서버가 {wait_sec:.0f}초 안에 뜨지 않았습니다. "
                           f"logs 폴더와 'toss-trader dashboard' 실행 결과를 확인하세요.")
            sleep(0.5)
            waited += 0.5
    if open_browser:
        opener(url)
    return 0, f"대시보드: {url} ({'새로 켰습니다' if started else '이미 켜져 있습니다'})"


def serve(config: Config, *, port: int = 8765, config_dir: Path = Path("config"), open_browser: bool = True) -> int:
    import webbrowser

    from toss_trader.control import _cancel_all_live

    def cancel_live() -> None:
        ledger = Ledger.open(config.app.paths.db_path)
        try:
            lines = asyncio.run(_cancel_all_live(config))
            ledger.add_alert("WARN", "STOP_LIVE_CANCEL", "; ".join(lines) or "실계좌 미체결 없음")
        except Exception as e:
            ledger.add_alert("ERROR", "STOP_LIVE_CANCEL_FAILED", f"{type(e).__name__} — 토스 앱에서 확인하세요")
        finally:
            ledger.close()

    url = f"http://{HOST}:{port}"
    state = probe(port)
    if state == "ours":  # 같은 포트로 두 번 뜨지 않는다(예약 작업이 1분마다 다시 깨워도 여기서 끝난다)
        print(f"대시보드가 이미 켜져 있습니다: {url}")
        if open_browser:
            webbrowser.open(url)
        return 0
    if state == "other":
        print(f"{port}번 포트를 다른 프로그램이 쓰고 있습니다.", file=sys.stderr)
        return 1
    try:
        server, _ = build_server(config, port=port, config_dir=config_dir, cancel_live=cancel_live)
    except OSError as e:  # 확인과 묶기 사이에 다른 프로세스가 먼저 떴다
        print(f"대시보드를 시작하지 못했습니다(포트 {port}): {e}", file=sys.stderr)
        return 0 if probe(port) == "ours" else 1
    print(f"대시보드: {url}  (종료: Ctrl+C)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
