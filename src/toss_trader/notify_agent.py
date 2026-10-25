"""사용자 세션 알림 에이전트 (Task 14). 로그온 시 작업 스케줄러로 시작한다.

    uv run python -m toss_trader.notify_agent

`alerts`에서 아직 전달하지 않은 알림을 읽어 Windows 토스트로 띄우고 `delivered_at`을 기록한다.
`windows-toasts`가 없으면(다른 OS·테스트) 콘솔에 출력한다.
"""

from __future__ import annotations

import argparse
import time
from collections.abc import Callable
from datetime import datetime
from zoneinfo import ZoneInfo

from toss_trader.ledger import Ledger

KST = ZoneInfo("Asia/Seoul")
Show = Callable[[str, str], None]


def _console(title: str, body: str) -> None:
    print(f"[{title}] {body}")


def windows_toaster() -> Show:
    try:
        from windows_toasts import Toast, WindowsToaster
    except ImportError:
        return _console
    toaster = WindowsToaster("toss-trader")

    def show(title: str, body: str) -> None:
        t = Toast()
        t.text_fields = [title, body]
        toaster.show_toast(t)

    return show


def deliver_pending(ledger: Ledger, show: Show, limit: int = 20) -> int:
    rows = ledger.conn.execute(
        "SELECT id, level, code, message FROM alerts WHERE delivered_at IS NULL ORDER BY id LIMIT ?", (limit,)
    ).fetchall()
    for aid, level, code, message in rows:
        show(f"{level} · {code}", message[:250])
        ledger.conn.execute("UPDATE alerts SET delivered_at=? WHERE id=?", (datetime.now(KST).isoformat(), aid))
    return len(rows)


def main(argv: list[str] | None = None) -> int:
    from toss_trader.config import load_config

    p = argparse.ArgumentParser(prog="notify_agent")
    p.add_argument("--config-dir", default="config")
    p.add_argument("--once", action="store_true")
    p.add_argument("--interval", type=float, default=5.0)
    args = p.parse_args(argv)
    ledger = Ledger.open(load_config(args.config_dir).app.paths.db_path)
    show = windows_toaster()
    while True:
        deliver_pending(ledger, show)
        if args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
