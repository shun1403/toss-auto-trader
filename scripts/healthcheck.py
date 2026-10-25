"""트레이더 하트비트 감시 (Task 14-6). 작업 스케줄러로 5분마다 실행.

트레이더가 `control_state.heartbeat`에 남긴 시각이 3분 넘게 지났으면 알림(같은 장애는 1회, 복구 시 1회).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from toss_trader.config import load_config
from toss_trader.ledger import Ledger
from toss_trader.notifier import Notifier

KST = ZoneInfo("Asia/Seoul")
MAX_AGE = timedelta(minutes=3)


def check_heartbeat(ledger: Ledger, now: datetime) -> bool:
    n = Notifier(ledger)
    hb = ledger.get_state("heartbeat")
    if hb is None or now - datetime.fromisoformat(hb) > MAX_AGE:
        n.error("HEARTBEAT_STALE", f"트레이더 하트비트 없음/지연 (마지막 {hb or '없음'})", level="CRITICAL")
        return False
    n.recovered("HEARTBEAT_STALE", "트레이더 하트비트 복구")
    return True


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--config-dir", default="config")
    args = p.parse_args()
    ledger = Ledger.open(load_config(args.config_dir).app.paths.db_path)
    return 0 if check_heartbeat(ledger, datetime.now(KST)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
