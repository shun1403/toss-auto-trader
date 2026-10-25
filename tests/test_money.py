from decimal import Decimal

import pytest

from toss_trader.money import (
    buy_quantity,
    estimate_commission,
    is_valid_tick,
    round_to_tick,
    tick_size,
)


@pytest.mark.parametrize(
    ("price", "tick"),
    [
        (1, 1), (1_999, 1), (2_000, 5), (4_995, 5), (5_000, 10), (19_990, 10), (20_000, 50),
        (49_950, 50), (50_000, 100), (199_900, 100), (200_000, 500), (499_500, 500),
        (500_000, 1_000), (1_500_000, 1_000),
    ],
)
def test_stock_tick(price, tick):
    assert tick_size(price, is_etf=False) == tick


@pytest.mark.parametrize(("price", "tick"), [(1, 1), (1_999, 1), (2_000, 5), (26_105, 5), (870_000, 5)])
def test_etf_tick(price, tick):
    assert tick_size(price, is_etf=True) == tick


def test_round_to_tick():
    assert round_to_tick(26_103, is_etf=True, direction="down") == 26_100
    assert round_to_tick(26_103, is_etf=True, direction="up") == 26_105
    assert round_to_tick(26_105, is_etf=True, direction="up") == 26_105
    assert round_to_tick(19_995, is_etf=False, direction="up") == 20_000
    assert is_valid_tick(26_105, is_etf=True)
    assert not is_valid_tick(26_103, is_etf=True)
    assert not is_valid_tick(0, is_etf=True)


def test_round_to_tick_up_crosses_band():
    # 1,999 → 위로 올리면 2,000(5원 단위 시작)
    assert round_to_tick(1_999, is_etf=True, direction="up") == 1_999
    assert round_to_tick(2_001, is_etf=True, direction="down") == 2_000


def test_commission_estimate_rounds_up():
    assert estimate_commission(78_315, Decimal("0.00015")) == 12  # 11.747 → 12
    assert estimate_commission(0, Decimal("0.00015")) == 0


def test_buy_quantity():
    assert buy_quantity(80_000, 26_105, Decimal("0.00015")) == 3
    assert buy_quantity(78_315, 26_105, Decimal("0.00015")) == 2  # 3주는 수수료 포함 시 초과
    assert buy_quantity(10_000, 26_105, Decimal("0.00015")) == 0
    assert buy_quantity(-5, 26_105, Decimal("0")) == 0
    with pytest.raises(ValueError):
        buy_quantity(10_000, 0, Decimal("0"))
