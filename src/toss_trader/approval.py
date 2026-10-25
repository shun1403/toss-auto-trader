"""승인 모드 (계획서 10.1, Task 11-5).

- 15:00 판단으로 위험 게이트를 통과한 주문은 AWAITING_USER로 대기한다. 마감은 15:10.
- 승인은 두 단계다. CLI(`approve <id>`)는 DB에 USER_APPROVED만 기록하고(`grant`),
  트레이더가 그 intent를 집어 **위험 게이트를 다시 돌린 뒤** 통과하면 제출한다(`process_granted`).
  같은 프로세스에서는 `approve()`가 두 단계를 한 번에 한다.
- 마감이 지난 대기·승인 건은 EXPIRED로 자동 거절된다.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import datetime, time
from typing import Any

from toss_trader.execution import Executor, IntentState
from toss_trader.logsetup import get_logger
from toss_trader.risk import ApprovedOrder, RiskResult

log = get_logger(__name__)

Reevaluate = Callable[[dict[str, Any]], Awaitable[RiskResult]]


class ApprovalError(RuntimeError):
    pass


class ApprovalQueue:
    def __init__(
        self,
        executor: Executor,
        reevaluate: Reevaluate,
        *,
        deadline: time = time(15, 10),
        now: Callable[[], datetime],
    ):
        self.ex = executor
        self._reevaluate = reevaluate
        self._deadline = deadline
        self._now = now

    def _expired(self, row: dict[str, Any]) -> bool:
        now = self._now()
        created = datetime.fromisoformat(row["created_at"])
        return now.date() != created.date() or now.timetz().replace(tzinfo=None) > self._deadline

    def request(self, order: ApprovedOrder, risk_json: str) -> None:
        self.ex.set_state(order.intent_id, IntentState.AWAITING_USER, risk_result_json=risk_json)
        self.ex.ledger.add_alert("INFO", "APPROVAL_REQUESTED",
                                 f"{order.side} {order.symbol} {order.qty}주 @ {order.limit_price:,} — "
                                 f"toss-trader approve {order.intent_id[:8]} (마감 {self._deadline:%H:%M})")

    def pending(self) -> list[dict[str, Any]]:
        return self.ex.intents_in({IntentState.AWAITING_USER})

    def find(self, prefix: str) -> dict[str, Any]:
        rows = [r for r in self.ex.intents_in({IntentState.AWAITING_USER, IntentState.USER_APPROVED})
                if r["intent_id"].startswith(prefix)]
        if len(rows) != 1:
            raise ApprovalError(f"승인 대기 주문을 찾을 수 없음(또는 여러 건): {prefix}")
        return rows[0]

    def grant(self, prefix: str, by: str) -> str:
        row = self.find(prefix)
        if row["state"] != IntentState.AWAITING_USER:
            raise ApprovalError("이미 승인됨")
        if self._expired(row):
            self.ex.expire(row["intent_id"], "승인 마감 경과")
            raise ApprovalError("승인 마감(15:10)이 지나 자동 거절됨")
        self.ex.set_state(row["intent_id"], IntentState.USER_APPROVED, approved_by=by,
                          approved_at=self._now().isoformat())
        return row["intent_id"]

    def reject(self, prefix: str, by: str) -> str:
        row = self.find(prefix)
        self.ex.set_state(row["intent_id"], IntentState.REJECTED, approved_by=by,
                          risk_result_json=json.dumps({"rejected_by": by}))
        return row["intent_id"]

    async def process_granted(self) -> list[tuple[str, IntentState]]:
        out = []
        for row in self.ex.intents_in({IntentState.USER_APPROVED}):
            iid = row["intent_id"]
            if self._expired(row):
                self.ex.expire(iid, "승인 후 마감 경과")
                out.append((iid, IntentState.EXPIRED))
                continue
            result = await self._reevaluate(row)
            if not result.approved or result.order is None:
                self.ex.set_state(iid, IntentState.REJECTED, risk_result_json=result.to_json())
                self.ex.ledger.add_alert("WARN", "APPROVAL_RISK_REJECTED",
                                         f"intent={iid[:8]} 승인 시 재검증 거부: {[r.value for r in result.rejects]}")
                out.append((iid, IntentState.REJECTED))
                continue
            out.append((iid, await self.ex.submit(result.order)))
        return out

    async def approve(self, prefix: str, by: str = "cli") -> IntentState:
        iid = self.grant(prefix, by)
        for done_id, state in await self.process_granted():
            if done_id == iid:
                return state
        raise ApprovalError("승인 처리 결과 없음")

    def expire_overdue(self) -> list[str]:
        expired = []
        for row in self.ex.intents_in({IntentState.AWAITING_USER, IntentState.USER_APPROVED}):
            if self._expired(row):
                self.ex.expire(row["intent_id"], "승인 마감 경과")
                expired.append(row["intent_id"])
        return expired
