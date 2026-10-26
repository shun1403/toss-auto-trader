"""승인 모드 (계획서 10.1, Task 11-5).

- 판단에서 위험 게이트를 통과한 주문은 AWAITING_USER로 대기한다. 마감은 요청 후 `approval_window_min`분,
  단 하루 마지막 마감(`approval_deadline`, 기본 15:10)을 넘지 않는다. 놓쳐도 다음 판단 시각에 다시 판단한다.
- 승인은 두 단계다. CLI(`approve <id>`)는 DB에 USER_APPROVED만 기록하고(`grant`),
  트레이더가 그 intent를 집어 **위험 게이트를 다시 돌린 뒤** 통과하면 제출한다(`process_granted`).
  같은 프로세스에서는 `approve()`가 두 단계를 한 번에 한다.
- 마감이 지난 대기·승인 건은 EXPIRED로 자동 거절된다.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from toss_trader.config import Schedule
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
        schedule: Schedule | None = None,
        now: Callable[[], datetime],
    ):
        self.ex = executor
        self._reevaluate = reevaluate
        self.schedule = schedule or Schedule()
        self._now = now

    def deadline(self, row: dict[str, Any]) -> datetime:
        return self.schedule.approval_deadline_for(datetime.fromisoformat(row["created_at"]))

    def _expired(self, row: dict[str, Any]) -> bool:
        return self._now() > self.deadline(row)

    def request(self, order: ApprovedOrder, risk_json: str) -> None:
        self.ex.set_state(order.intent_id, IntentState.AWAITING_USER, risk_result_json=risk_json)
        until = self.schedule.approval_deadline_for(self._now())
        self.ex.ledger.add_alert("INFO", "APPROVAL_REQUESTED",
                                 f"{order.side} {order.symbol} {order.qty}주 @ {order.limit_price:,} — "
                                 f"toss-trader approve {order.intent_id[:8]} (마감 {until:%H:%M})")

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
            raise ApprovalError(f"승인 마감({self.deadline(row):%H:%M})이 지나 자동 거절됨. 다음 판단 시각에 다시 판단한다")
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
