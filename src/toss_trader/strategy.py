"""Signal 생성 (Task 9). 전략은 주문 API에 접근하지 않는다 — `Signal`만 만든다.

- 판단(decision_times마다): 근거 카드(`Dossier`)가 BUY/SELL이면 같은 내용의 `Signal`.
- 장중 손절 감시(6.10): 09:10~15:15에 실시간 체결가가 평균매입가 × (1 − 3%) 이하로 내려가면
  즉시 매도 `Signal`(종목당 하루 1회). 승인 모드에서는 이후 승인 절차를 거친다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal

from toss_trader.config import Mode
from toss_trader.evidence import Decision, Dossier
from toss_trader.money import round_to_tick


@dataclass(frozen=True)
class Signal:
    symbol: str
    action: str  # BUY | SELL
    qty: int
    limit_price: int
    dossier_id: int | None
    reason: str = ""


def make_signal(dossier: Dossier, dossier_id: int | None) -> Signal | None:
    if dossier.decision is Decision.HOLD or not dossier.qty or not dossier.limit_price:
        return None
    reason = ",".join(dossier.reason_codes) if dossier.decision is Decision.SELL else ""
    return Signal(dossier.symbol, dossier.decision.value, dossier.qty, dossier.limit_price, dossier_id, reason)


class StopLossMonitor:
    def __init__(self, *, stop_loss_pct: Decimal, window: tuple[time, time]):
        self._ratio = 1 - stop_loss_pct / 100
        self._window = window
        self._fired: set[tuple[str, date]] = set()

    def on_price(
        self, symbol: str, price: int, now: datetime, *, qty: int, avg_cost: Decimal | None, best_bid: int | None
    ) -> Signal | None:
        if qty <= 0 or avg_cost is None or best_bid is None:
            return None
        t = now.timetz().replace(tzinfo=None)
        if not self._window[0] <= t <= self._window[1]:
            return None
        key = (symbol, now.date())
        if key in self._fired or Decimal(price) > avg_cost * self._ratio:
            return None
        self._fired.add(key)
        return Signal(symbol, "SELL", qty, round_to_tick(best_bid, is_etf=True, direction="down"), None,
                      "STOP_LOSS_INTRADAY")


class ForceSignalNotAllowed(RuntimeError):
    pass


def force_signal(
    mode: Mode, *, symbol: str, name: str, action: str, qty: int, limit_price: int, now: datetime, version: str
) -> Dossier:
    """`--force-signal BUY|SELL`: 근거 체계를 건너뛰고 주문 경로만 점검한다. 페이퍼 모드 전용.

    위험 게이트는 그대로 거친다. 근거 카드에는 FORCE_SIGNAL로 기록된다.
    """
    if mode is not Mode.PAPER:
        raise ForceSignalNotAllowed(f"--force-signal은 페이퍼 모드에서만 허용된다 (현재 {mode.value})")
    if action not in ("BUY", "SELL"):
        raise ValueError(action)
    return Dossier(now, version, symbol, name, Decision(action), qty, limit_price, {}, ["FORCE_SIGNAL"], now)
