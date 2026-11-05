"""로컬 대시보드 서버 (표준 라이브러리만 사용).

    uv run toss-trader dashboard        → http://127.0.0.1:8765

- 127.0.0.1에만 바인딩한다(같은 PC에서만 접속). 외출 중에는 텔레그램을 쓴다.
- 조작(긴급정지·재개·모드·승인·거절·입금 분류)은 POST + 서버 시작 시 만든 토큰 + Host 검사가 모두 맞아야 한다.
- 승인은 DB에 기록만 한다. 트레이더가 위험 게이트를 다시 돌린 뒤 제출한다(CLI·텔레그램과 동일).
"""

from __future__ import annotations

import asyncio
import json
import secrets
import threading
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
            if action == "classify":
                try:
                    ledger.classify(int(body.get("id")), body.get("kind"))  # type: ignore[arg-type]
                except (TypeError, ValueError, LedgerError) as e:
                    return False, f"분류 실패: {e}"
                return True, f"분류했습니다. 전략 현금 {ledger.strategy_cash():,}원"
            return False, "알 수 없는 동작"
        finally:
            ledger.close()


def make_handler(config: Config, token: str, port: int, config_dir: Path, actions: DashboardActions):
    html_template = resources.files("toss_trader.dashboard").joinpath("static/index.html").read_text(encoding="utf-8")
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        server_version = "toss-trader-dashboard"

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
            ok, message = actions.run(self.path.rsplit("/", 1)[-1], body if isinstance(body, dict) else {})
            log.info("dashboard_action", action=self.path, ok=ok)
            return self._json(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {"ok": ok, "message": message})

    return Handler


def build_server(config: Config, *, port: int = 8765, config_dir: Path = Path("config"), now=None,
                 cancel_live=None) -> tuple[ThreadingHTTPServer, str]:
    token = secrets.token_urlsafe(32)
    actions = DashboardActions(config, lambda: Ledger.open(config.app.paths.db_path),
                               now=now or (lambda: datetime.now(KST)), cancel_live=cancel_live)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(config, token, port, config_dir, actions))
    return server, token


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

    server, _ = build_server(config, port=port, config_dir=config_dir, cancel_live=cancel_live)
    url = f"http://127.0.0.1:{port}"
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
