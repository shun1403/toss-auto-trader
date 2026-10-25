"""금액·호가 계산. 원화는 정수(원), 비율은 Decimal (계획서 7.1)."""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Literal

# (상한 미만, 호가 단위)
_STOCK_TICKS = [
    (2_000, 1),
    (5_000, 5),
    (20_000, 10),
    (50_000, 50),
    (200_000, 100),
    (500_000, 500),
]
_STOCK_TOP_TICK = 1_000
_ETF_TICKS = [(2_000, 1)]
_ETF_TOP_TICK = 5


def tick_size(price: int, *, is_etf: bool) -> int:
    if price <= 0:
        raise ValueError(f"가격은 양수여야 함: {price}")
    table, top = (_ETF_TICKS, _ETF_TOP_TICK) if is_etf else (_STOCK_TICKS, _STOCK_TOP_TICK)
    for bound, tick in table:
        if price < bound:
            return tick
    return top


def is_valid_tick(price: int, *, is_etf: bool) -> bool:
    return price > 0 and price % tick_size(price, is_etf=is_etf) == 0


def round_to_tick(price: int, *, is_etf: bool, direction: Literal["up", "down"]) -> int:
    if is_valid_tick(price, is_etf=is_etf):
        return price
    tick = tick_size(price, is_etf=is_etf)
    down = price - price % tick
    if direction == "down":
        return down
    up = down + tick
    while not is_valid_tick(up, is_etf=is_etf):  # 상위 구간으로 넘어간 경우
        up += 1
    return up


def estimate_commission(amount_krw: int, rate: Decimal) -> int:
    """주문 전 수수료 추정(보수적으로 올림). 실제 수수료는 체결 값을 쓴다."""
    if amount_krw <= 0:
        return 0
    return int((Decimal(amount_krw) * rate).to_integral_value(rounding=ROUND_CEILING))


def buy_quantity(budget_krw: int, limit_price: int, commission_rate: Decimal) -> int:
    """floor(buy_budget / (지정가 × (1 + 수수료율))), 그리고 수수료 올림 추정까지 예산 안이어야 한다."""
    if limit_price <= 0:
        raise ValueError("지정가는 양수여야 함")
    if budget_krw <= 0:
        return 0
    qty = int((Decimal(budget_krw) / (Decimal(limit_price) * (1 + commission_rate))).to_integral_value(ROUND_FLOOR))
    while qty > 0 and qty * limit_price + estimate_commission(qty * limit_price, commission_rate) > budget_krw:
        qty -= 1
    return max(qty, 0)
