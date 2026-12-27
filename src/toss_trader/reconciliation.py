"""대사와 외부 입금 격리 (계획서 7.1, Task 13).

실행 시점: 시작 시, 주문 전, 체결 후, 14:55, 15:20, 장 마감 후.
비교: 보유(holdings), 미체결(orders?status=OPEN), 현금(buying-power).

처리
- 불일치가 보이면 먼저 REST로 주문을 재동기화하고 다시 비교한다.
- 그래도 맞지 않지만 마지막 주문 활동이 30초 안이면 체결 이벤트 지연으로 보고 다음 대사로 미룬다.
- 수동 매매·원장에 없는 주문/보유 → HALT_BUY
- 현금 초과(> 기대 + 1,000원) → 차액을 QUARANTINED_DEPOSIT으로 격리(예산에 넣지 않음)
- 현금 부족 → HALT_ALL (수동 매매·모르는 주문이 함께 있으면 현금 비교는 건너뛰고 HALT_BUY만)
  - 예외: 부족액이 '운용하지 않는 돈'(격리·제외한 입금, 운용 자금에서 빼 둔 돈) 잔액 이내이고 최근 주문 활동이 없으면,
    그 돈을 사용자가 계좌 밖으로 빼낸 것으로 보고 EXTERNAL_OUT으로 기록한 뒤 통과시킨다(경고 알림). 전략 현금은 여전히
    계좌 현금이 전부 뒷받침한다. 잔액을 1원이라도 넘으면 전략 돈이 빈 것이므로 그대로 HALT_ALL이다.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

from toss_trader.execution import Executor, IntentState, OPEN_STATES
from toss_trader.ledger import Ledger
from toss_trader.logsetup import get_logger
from toss_trader.models import Order
from toss_trader.risk import HaltState

log = get_logger(__name__)

DEPOSIT_TOLERANCE_KRW = 1_000
FILL_GRACE = timedelta(seconds=30)


class AccountPort(Protocol):
    async def holdings(self) -> dict[str, int]: ...
    async def cash_buying_power(self) -> int: ...
    async def open_orders(self) -> list[Order]: ...


class ClientAccount:
    """실제 토스 API 계좌 조회."""

    def __init__(self, client: Any):
        self._c = client

    async def holdings(self) -> dict[str, int]:
        return {h.symbol: int(h.quantity) for h in await self._c.get_holdings() if h.quantity > 0}

    async def cash_buying_power(self) -> int:
        return (await self._c.get_buying_power()).cash_buying_power

    async def open_orders(self) -> list[Order]:
        return await self._c.list_orders("OPEN")


class PaperAccount:
    def __init__(self, paper: Any):
        self._p = paper

    async def holdings(self) -> dict[str, int]:
        return {k: v for k, v in self._p.holdings.items() if v > 0}

    async def cash_buying_power(self) -> int:
        return await self._p.get_buying_power()

    async def open_orders(self) -> list[Order]:
        return await self._p.list_orders("OPEN")


@dataclass
class ReconResult:
    ok: bool
    deferred: bool = False
    diffs: list[dict[str, Any]] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    quarantined_krw: int = 0
    external_out_krw: int = 0


class Reconciler:
    def __init__(
        self,
        ledger: Ledger,
        account: AccountPort,
        executor: Executor,
        *,
        commission_rate: Decimal,
        now: Callable[[], datetime],
        on_halt: Callable[[HaltState, str], Any] | None = None,
    ):
        self.ledger = ledger
        self.account = account
        self.ex = executor
        self.rate = commission_rate
        self._now = now
        self._on_halt = on_halt

    async def run(self, trigger: str) -> ReconResult:
        try:
            diffs = await self._compare()
            if diffs:
                await self.ex.sync()
                diffs = await self._compare()
            result = await self._handle(diffs)
        except Exception as e:  # 조회 실패도 대사 실패다(fail closed)
            log.error("reconciliation_error", error=f"{type(e).__name__}: {e}")
            result = ReconResult(False, diffs=[{"kind": "ERROR", "detail": f"{type(e).__name__}: {e}"}],
                                 actions=["HALT_BUY"])
            await self._halt(HaltState.HALT_BUY, f"대사 실행 실패: {type(e).__name__}")
        self.ledger.conn.execute(
            "INSERT INTO reconciliation_runs(trigger, ok, diffs_json) VALUES (?,?,?)",
            (trigger, int(result.ok), json.dumps({"diffs": result.diffs, "actions": result.actions,
                                                  "deferred": result.deferred}, ensure_ascii=False)),
        )
        if not result.ok and not result.deferred:
            self.ledger.add_alert("CRITICAL", "RECONCILIATION_FAILED", f"{trigger}: {result.diffs}")
        return result

    async def _compare(self) -> list[dict[str, Any]]:
        diffs: list[dict[str, Any]] = []
        broker_hold = await self.account.holdings()
        ledger_hold = {p.symbol: p.qty for p in self.ledger.positions()}
        for sym in sorted(set(broker_hold) | set(ledger_hold)):
            b, l_ = broker_hold.get(sym, 0), ledger_hold.get(sym, 0)
            if b != l_:
                kind = "UNKNOWN_HOLDING" if l_ == 0 else "HOLDING_MISMATCH"
                diffs.append({"kind": kind, "symbol": sym, "broker": b, "ledger": l_})

        known = {r[0] for r in self.ledger.conn.execute(
            "SELECT order_id FROM broker_orders WHERE intent_id IS NOT NULL")}
        for o in await self.account.open_orders():
            if o.order_id not in known:
                diffs.append({"kind": "UNKNOWN_ORDER", "order_id": o.order_id, "symbol": o.symbol, "side": o.side})

        cash = await self.account.cash_buying_power()
        reservation = self.ex.open_buy_reservation_krw(self.rate)
        expected = self.ledger.strategy_cash() + self.ledger.excluded_external_cash_krw() - reservation
        if cash > expected + DEPOSIT_TOLERANCE_KRW:
            diffs.append({"kind": "CASH_EXCESS", "broker": cash, "expected": expected, "diff": cash - expected})
        elif cash < expected - self._shortfall_tolerance(reservation):
            diffs.append({"kind": "CASH_SHORTFALL", "broker": cash, "expected": expected, "diff": cash - expected})
        return diffs

    def _shortfall_tolerance(self, reservation: int) -> int:
        # 미체결 매수 예약금의 수수료 추정(올림) 차이만큼만 허용
        return 0 if reservation == 0 else max(10, int(Decimal(reservation) * self.rate) + 1)

    def _recent_order_activity(self) -> bool:
        now = self._now()
        for row in self.ex.intents_in(OPEN_STATES | {IntentState.FILLED, IntentState.CANCELED}):
            ts = row.get("updated_at") or row.get("submitted_at")
            if ts and now - datetime.fromisoformat(ts) <= FILL_GRACE:
                return True
        return False

    async def _handle(self, diffs: list[dict[str, Any]]) -> ReconResult:
        if not diffs:
            return ReconResult(True)
        result = ReconResult(False, diffs=diffs)
        structural = [d for d in diffs if d["kind"] in ("HOLDING_MISMATCH", "UNKNOWN_HOLDING", "UNKNOWN_ORDER")]
        if structural and self._recent_order_activity() and not any(d["kind"] == "UNKNOWN_ORDER" for d in diffs):
            result.deferred = True
            result.actions.append("DEFER_FILL_GRACE")
            return result
        if structural:
            result.actions.append("HALT_BUY")
            await self._halt(HaltState.HALT_BUY, f"수동 매매 또는 원장에 없는 주문/보유: {structural}")
        for d in diffs:
            if d["kind"] == "CASH_EXCESS" and not structural:
                qid = self.ledger.quarantine_deposit(d["diff"], f"대사 현금 초과 (브로커 {d['broker']:,} / 기대 {d['expected']:,})")
                result.quarantined_krw += d["diff"]
                result.actions.append(f"QUARANTINE#{qid}")
                self.ledger.add_alert("WARN", "QUARANTINED_DEPOSIT",
                                      f"{d['diff']:,}원 격리 — toss-trader classify {qid} dividend|ignore")
            elif d["kind"] == "CASH_SHORTFALL" and not structural:  # 수동 주문·보유가 있으면 현금 비교는 무의미
                missing = -d["diff"]
                if 0 < missing <= self.ledger.excluded_external_cash_krw() and not self._recent_order_activity():
                    # 모자란 만큼이 전부 '운용하지 않는 돈'이다 → 사용자가 그 돈을 계좌 밖으로 빼낸 것. 전략 현금은 그대로 있다.
                    oid = self.ledger.record_external_out(
                        missing, f"대사: 운용하지 않는 돈이 계좌 밖으로 나감 (브로커 {d['broker']:,} / 기대 {d['expected']:,})")
                    result.external_out_krw += missing
                    result.actions.append(f"EXTERNAL_OUT#{oid}")
                    self.ledger.add_alert(
                        "WARN", "OUTSIDE_CASH_LEFT",
                        f"운용하지 않는 돈 {missing:,}원이 계좌에서 빠져나갔습니다(운용 자금은 그대로). "
                        f"남은 운용하지 않는 돈 {self.ledger.excluded_external_cash_krw():,}원")
                else:
                    result.actions.append("HALT_ALL")
                    await self._halt(HaltState.HALT_ALL, f"현금 부족: 브로커 {d['broker']:,} < 기대 {d['expected']:,}")
        # 격리·계좌 밖으로 나간 돈 기록만 한 경우는 대사 성공으로 본다(예산은 그대로)
        result.ok = all(a.startswith(("QUARANTINE", "EXTERNAL_OUT")) for a in result.actions)
        return result

    async def _halt(self, state: HaltState, reason: str) -> None:
        self.ledger.log_event("CRITICAL", state.value, reason)
        if self._on_halt is not None:
            r = self._on_halt(state, reason)
            if asyncio.iscoroutine(r):
                await r
