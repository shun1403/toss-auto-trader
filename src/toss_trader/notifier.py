"""알림 (계획서 10.1, Task 14).

알림은 `alerts` 테이블에 쌓고, 사용자 세션의 `notify_agent`가 Windows 토스트로 보여 준다
(Windows 서비스는 세션 0 격리로 토스트를 직접 띄울 수 없다).
같은 오류는 최초 1회와 복구 시 1회만 알린다.
"""

from __future__ import annotations

from toss_trader.ledger import Ledger


class Notifier:
    def __init__(self, ledger: Ledger):
        self.ledger = ledger

    def info(self, code: str, message: str) -> int:
        return self.ledger.add_alert("INFO", code, message)

    def warn(self, code: str, message: str) -> int:
        return self.ledger.add_alert("WARN", code, message)

    def error(self, code: str, message: str, level: str = "ERROR") -> int | None:
        """반복 오류 억제: 이미 활성인 오류면 다시 알리지 않는다."""
        key = f"alert_active:{code}"
        if self.ledger.get_state(key):
            return None
        self.ledger.set_state(key, "1")
        return self.ledger.add_alert(level, code, message)

    def recovered(self, code: str, message: str = "") -> int | None:
        key = f"alert_active:{code}"
        if not self.ledger.get_state(key):
            return None
        self.ledger.set_state(key, None)
        return self.ledger.add_alert("INFO", f"{code}_RECOVERED", message or f"{code} 복구")
