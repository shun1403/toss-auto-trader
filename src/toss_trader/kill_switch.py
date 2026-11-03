"""킬 스위치와 중지 상태 (계획서 7.2·7.3, Task 14).

- `state/KILL` 파일 또는 DB 중지 플래그가 있으면 신규 주문을 막는다(위험 게이트 ②).
- 중지 단계: HALT_BUY_TODAY(당일 신규 매수 중지, 다음 날 자동 해제) < HALT_BUY < HALT_ALL.
  자동 중지는 올리기만 한다. 내리는 것은 사람이 `resume --confirm`으로 한다.
  예외: 일시적 원인(연속 API 오류, 시세 지연, 시계 오차, 대사 실패)으로 걸린 HALT_BUY는 그 원인을 포함해
  모든 중지 조건이 10분 넘게 사라지면 스스로 풀린다(`auto_recover`). 손실 한도·403·UNKNOWN 주문·주문 폭주·
  공인 IP 변경·킬 스위치·HALT_ALL은 계속 사람이 푼다.
- `evaluate_auto_halts`: 자동 중지 조건(손실 한도, 연속 API 오류, 시세 지연, 시계 오차, 대사 실패,
  UNKNOWN 5분 이상, 분당 주문 시도 3회 초과, 공인 IP 변경, 403)을 판정한다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from toss_trader.config import RiskConfig
from toss_trader.ledger import Ledger
from toss_trader.logsetup import get_logger
from toss_trader.risk import HaltState

log = get_logger(__name__)

_RANK = {HaltState.NONE: 0, HaltState.HALT_BUY_TODAY: 1, HaltState.HALT_BUY: 2, HaltState.HALT_ALL: 3}
UNKNOWN_MAX_AGE_SEC = 300
MAX_CLOCK_SKEW_SEC = 2.0
AUTO_CLEAR_CODES = ("API_ERRORS", "PRICE_DELAYED", "CLOCK_SKEW", "RECONCILIATION_FAILED")
AUTO_CLEAR_AFTER = timedelta(minutes=10)


class KillSwitch:
    def __init__(self, ledger: Ledger, kill_file: Path):
        self.ledger = ledger
        self.kill_file = Path(kill_file)

    def kill_active(self) -> bool:
        return self.kill_file.exists()

    def activate(self, reason: str) -> None:
        self.kill_file.parent.mkdir(parents=True, exist_ok=True)
        self.kill_file.write_text(f"{datetime.now().isoformat()} {reason}\n", encoding="utf-8")
        self.escalate(HaltState.HALT_ALL, f"킬 스위치: {reason}")

    def halt_state(self, today: date) -> HaltState:
        state = HaltState(self.ledger.get_state("halt_state", HaltState.NONE.value))
        if state is HaltState.HALT_BUY_TODAY and self.ledger.get_state("halt_buy_today_date") != today.isoformat():
            return HaltState.NONE
        return state

    def escalate(self, state: HaltState, reason: str, today: date | None = None) -> bool:
        today = today or date.today()
        current = self.halt_state(today)
        if _RANK[state] <= _RANK[current]:
            return False
        self.ledger.set_state("halt_state", state.value)
        self.ledger.set_state("halt_reason", reason)
        if state is HaltState.HALT_BUY_TODAY:
            self.ledger.set_state("halt_buy_today_date", today.isoformat())
        self.ledger.add_alert("CRITICAL", state.value, reason)
        self.ledger.log_event("CRITICAL", state.value, reason)
        log.error("halt_escalated", state=state.value, reason=reason)
        return True

    def resume(self, confirm: bool) -> None:
        if not confirm:
            raise PermissionError("resume에는 --confirm이 필요하다")
        if self.kill_file.exists():
            self.kill_file.unlink()
        self.ledger.set_state("halt_state", HaltState.NONE.value)
        self.ledger.set_state("halt_reason", "")
        self.ledger.set_state("ip_changed", None)
        self.ledger.add_alert("INFO", "RESUMED", "사용자가 중지를 해제함")
        self.ledger.log_event("INFO", "RESUMED", "resume --confirm")

    def auto_recover(self, active: list[tuple[HaltState, str]], now: datetime) -> str | None:
        """일시적 원인의 HALT_BUY를, 중지 조건이 AUTO_CLEAR_AFTER 동안 하나도 없으면 해제한다. 해제한 사유를 돌려준다."""
        reason = self.ledger.get_state("halt_reason") or ""
        transient = (
            self.halt_state(now.date()) is HaltState.HALT_BUY
            and not self.kill_active()
            and reason.startswith(AUTO_CLEAR_CODES)
        )
        if not transient or any(_RANK[s] >= _RANK[HaltState.HALT_BUY] for s, _ in active):
            self.ledger.set_state("halt_clear_since", None)
            return None
        since = self.ledger.get_state("halt_clear_since")
        if not since:
            self.ledger.set_state("halt_clear_since", now.isoformat())
            return None
        if now - datetime.fromisoformat(since) < AUTO_CLEAR_AFTER:
            return None
        self.ledger.set_state("halt_state", HaltState.NONE.value)
        self.ledger.set_state("halt_reason", "")
        self.ledger.set_state("halt_clear_since", None)
        msg = f"{reason} — 원인이 {AUTO_CLEAR_AFTER.seconds // 60}분 넘게 사라져 매수 중지를 자동 해제"
        self.ledger.add_alert("INFO", "AUTO_RESUMED", msg)
        self.ledger.log_event("INFO", "AUTO_RESUMED", msg)
        return reason

    def blocks_new_orders(self, today: date) -> bool:
        return self.kill_active() or self.halt_state(today) is HaltState.HALT_ALL


@dataclass(frozen=True)
class HealthInputs:
    realized_pnl_today: int
    equity: int | None
    peak_equity: int | None
    consecutive_api_errors: int
    price_delayed: bool
    clock_skew_sec: float | None
    reconciliation_ok: bool
    oldest_unknown_age_sec: float | None
    order_attempts_last_minute: int
    ip_changed: bool
    forbidden: bool


def evaluate_auto_halts(h: HealthInputs, risk: RiskConfig) -> list[tuple[HaltState, str]]:
    out: list[tuple[HaltState, str]] = []
    peak_ref = h.peak_equity or risk.initial_capital_krw
    if h.realized_pnl_today <= -risk.daily_loss_limit_krw(peak_ref):
        out.append((HaltState.HALT_BUY_TODAY, f"DAILY_LOSS {h.realized_pnl_today:,}원"))
    if h.equity is not None and h.peak_equity is not None and h.peak_equity - h.equity >= risk.drawdown_limit_krw(h.peak_equity):
        out.append((HaltState.HALT_ALL, f"MAX_DRAWDOWN {h.peak_equity - h.equity:,}원"))
    if h.forbidden:
        out.append((HaltState.HALT_ALL, "API_FORBIDDEN 403"))
    if h.consecutive_api_errors >= 3:
        out.append((HaltState.HALT_BUY, f"API_ERRORS 연속 {h.consecutive_api_errors}회"))
    if h.price_delayed:
        out.append((HaltState.HALT_BUY, "PRICE_DELAYED"))
    if h.clock_skew_sec is not None and abs(h.clock_skew_sec) > MAX_CLOCK_SKEW_SEC:
        out.append((HaltState.HALT_BUY, f"CLOCK_SKEW {h.clock_skew_sec:+.1f}s"))
    if not h.reconciliation_ok:
        out.append((HaltState.HALT_BUY, "RECONCILIATION_FAILED"))
    if h.oldest_unknown_age_sec is not None and h.oldest_unknown_age_sec >= UNKNOWN_MAX_AGE_SEC:
        out.append((HaltState.HALT_BUY, f"UNKNOWN_ORDER {h.oldest_unknown_age_sec:.0f}s"))
    if h.order_attempts_last_minute > risk.max_order_attempts_per_minute:
        out.append((HaltState.HALT_BUY, f"ORDER_RATE {h.order_attempts_last_minute}/분"))
    if h.ip_changed:
        out.append((HaltState.HALT_BUY, "PUBLIC_IP_CHANGED"))
    return out
