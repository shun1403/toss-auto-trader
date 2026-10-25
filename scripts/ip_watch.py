"""공인 IP 감시 (계획서 11.3, Task 14-6). 작업 스케줄러로 5분마다 실행.

- IP가 바뀌면 신규 매수 중지(HALT_BUY) + 알림. 사용자는 WTS에서 새 IP를 등록한 뒤 `resume --confirm`.
- 조회 실패는 3회 연속일 때만 알린다.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from datetime import date

import httpx

from toss_trader.config import load_config
from toss_trader.kill_switch import KillSwitch
from toss_trader.ledger import Ledger
from toss_trader.notifier import Notifier
from toss_trader.risk import HaltState

IP_SOURCES = ("https://api.ipify.org", "https://ifconfig.me/ip", "https://icanhazip.com")
FAIL_ALERT_AFTER = 3


def fetch_public_ip(get: Callable[[str], str]) -> str | None:
    for url in IP_SOURCES:
        try:
            ip = get(url).strip()
        except Exception:
            continue
        if ip and len(ip) <= 45 and all(ch.isdigit() or ch in ".:abcdefABCDEF" for ch in ip):
            return ip
    return None


def watch(ledger: Ledger, ks: KillSwitch, ip: str | None, today: date) -> str:
    n = Notifier(ledger)
    if ip is None:
        fails = int(ledger.get_state("ip_watch_failures", "0")) + 1
        ledger.set_state("ip_watch_failures", str(fails))
        if fails >= FAIL_ALERT_AFTER:
            n.error("IP_CHECK_FAILED", f"공인 IP 조회 {fails}회 연속 실패")
        return "FAILED"
    ledger.set_state("ip_watch_failures", "0")
    n.recovered("IP_CHECK_FAILED")
    known = ledger.get_state("public_ip")
    if known is None:
        ledger.set_state("public_ip", ip)
        return "INITIALIZED"
    if ip != known:
        ledger.set_state("public_ip", ip)
        ledger.set_state("ip_changed", "1")
        ks.escalate(HaltState.HALT_BUY, f"공인 IP 변경 {known} → {ip}: WTS 허용 IP 등록 후 resume --confirm", today)
        return "CHANGED"
    return "SAME"


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--config-dir", default="config")
    args = p.parse_args()
    config = load_config(args.config_dir)
    ledger = Ledger.open(config.app.paths.db_path)
    with httpx.Client(timeout=5) as http:
        ip = fetch_public_ip(lambda u: http.get(u).raise_for_status().text)
    result = watch(ledger, KillSwitch(ledger, config.app.paths.kill_file), ip, date.today())
    print(result)
    return 0 if result in ("SAME", "INITIALIZED") else 1


if __name__ == "__main__":
    raise SystemExit(main())
