"""배정금(운용 자금) 변경.

대시보드는 요청만 남기고(`control_state.capital_requested`), 트레이더가 다음 틱에 대사부터 다시 한 뒤 적용한다.
대시보드가 원장을 직접 고치지 않으므로 트레이더와 경합하지 않는다.

- 늘리기(`in`): 계좌에 있지만 운용하지 않던 돈(격리된 입금, 전에 줄여 둔 돈)을 편입한다. 그 잔액이 모자라면 거부한다.
  페이퍼·관찰 모드는 계좌가 가상이라 실제 입금이 없으므로, 모자란 만큼을 '페이퍼 가상 입금'으로 기록한 뒤 편입한다.
- 줄이기(`out`): 전략 현금 일부를 운용하지 않는 돈으로 돌린다. 현금이 모자라면 거부한다. 주식을 팔지 않는다.
- 판단할 수 없으면(대사 불일치, 계좌 조회 실패) 바꾸지 않는다.

배정금 변경은 손익이 아니다. 적용할 때 최고 평가자산(낙폭 한도의 기준점)을 같이 옮겨 적는다:
금액 한도면 같은 금액만큼, 비율 한도면 같은 비율로. 그래서 변경 전후의 낙폭(금액 또는 비율)이 같다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

from toss_trader.ledger import Ledger, LedgerError

MIN_CHANGE_KRW = 1_000  # 한 번에 바꾸는 최소 금액
MAX_CHANGE_KRW = 1_000_000_000  # 입력 실수 방지용 상한
MIN_REMAINING_EQUITY_KRW = 1_000  # 줄인 뒤에도 남겨야 하는 운용 자금(0원이면 낙폭 기준이 무의미해진다)
REQUEST_MAX_AGE_SEC = 120  # 트레이더가 꺼져 있던 동안의 오래된 요청은 버린다
REQUEST_KEY = "capital_requested"
RESULT_KEY = "capital_result"

Kind = Literal["in", "out"]


class CapitalRequestError(ValueError):
    pass


@dataclass(frozen=True)
class CapitalRequest:
    id: str
    kind: Kind
    amount: int
    at: datetime

    def to_json(self) -> str:
        return json.dumps({"id": self.id, "kind": self.kind, "amount": self.amount, "at": self.at.isoformat()})


def validate_amount(kind: Any, amount: Any) -> tuple[Kind, int]:
    """요청 모양만 본다(잔액은 트레이더가 대사 뒤에 확인한다)."""
    if kind not in ("in", "out"):
        raise CapitalRequestError("늘리기(in) 또는 줄이기(out)만 할 수 있습니다.")
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise CapitalRequestError("금액은 원 단위 정수로 입력하세요.")
    if amount < MIN_CHANGE_KRW:
        raise CapitalRequestError(f"한 번에 {MIN_CHANGE_KRW:,}원 이상만 바꿀 수 있습니다.")
    if amount > MAX_CHANGE_KRW:
        raise CapitalRequestError(f"한 번에 {MAX_CHANGE_KRW:,}원까지만 바꿀 수 있습니다.")
    return kind, amount


def parse_request(raw: str) -> CapitalRequest:
    try:
        d = json.loads(raw)
        kind, amount = validate_amount(d["kind"], d["amount"])
        return CapitalRequest(str(d["id"]), kind, amount, datetime.fromisoformat(d["at"]))
    except CapitalRequestError:
        raise
    except Exception as e:
        raise CapitalRequestError(f"요청 형식 오류: {type(e).__name__}") from e


def rebase_peak(peak: int, equity_before: int, delta: int, *, proportional: bool) -> int:
    """배정금을 delta(늘리면 +, 줄이면 −)만큼 바꿀 때의 새 최고 평가자산.

    - 금액 한도(proportional=False): 최고점도 delta만큼 옮긴다 → 낙폭 금액이 그대로다.
    - 비율 한도(proportional=True): 최고점 ÷ 평가자산 비율을 유지한다 → 낙폭 비율이 그대로다.
      (그냥 더하면 돈을 넣어 낙폭 비율을 희석할 수 있고, 빼면 가짜 낙폭이 생긴다.) 올림해서 한도 쪽으로 보수적이다.
    평가자산을 모르거나 0 이하면 금액 방식으로 옮긴다.
    """
    equity_after = equity_before + delta
    if proportional and equity_before > 0 and equity_after > 0:
        scaled = -(-peak * equity_after // equity_before)  # 올림
        return max(scaled, equity_after)
    return max(peak + delta, equity_after)


def apply_change(ledger: Ledger, kind: Kind, amount: int, note: str, *, today: date, at: str,
                 reserved_krw: int = 0, proportional: bool = False, halt_state: str = "NONE") -> int:
    """원장에 배정금 변경을 적고, 같은 트랜잭션에서 평가자산·최고점 기록을 새 기준으로 옮긴다."""
    delta = amount if kind == "in" else -amount
    with ledger.tx() as c:
        last = c.execute("SELECT equity, peak_equity FROM daily_risk ORDER BY date DESC LIMIT 1").fetchone()
        if kind == "in":
            cid = ledger.add_capital(amount, note, at=at)
        else:
            if last is not None and last[0] + delta < MIN_REMAINING_EQUITY_KRW:
                raise LedgerError(f"운용 자금을 {MIN_REMAINING_EQUITY_KRW:,}원 미만으로 줄일 수 없다")
            cid = ledger.remove_capital(amount, note, reserved_krw=reserved_krw, at=at)
        if last is not None:
            equity, peak = int(last[0]), int(last[1])
            c.execute(
                "INSERT INTO daily_risk(date, realized_pnl, peak_equity, equity, halt_state, capital_base) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(date) DO UPDATE SET realized_pnl=excluded.realized_pnl, "
                "peak_equity=excluded.peak_equity, equity=excluded.equity, capital_base=excluded.capital_base, "
                "updated_at=excluded.updated_at",
                (today.isoformat(), ledger.realized_pnl_net_on(today),
                 rebase_peak(peak, equity, delta, proportional=proportional), equity + delta, halt_state,
                 ledger.capital_base()),
            )
        return cid
