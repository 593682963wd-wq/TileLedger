"""固定W01金额和分摊守恒回归。"""

from decimal import Decimal as D

import pytest

from apps.core.contracts import BusinessError
from apps.finance.calculations import allocate_money, profit_rollup

pytestmark = pytest.mark.unit


def test_w01_not_double_counted() -> None:
    """两条利润路径固定得到1700，已归属6200不能再次扣除。"""
    result = profit_rollup(
        D("30000"), D("18000"), D("300"), D("3200"), D("6800"), D("1200"), D("6200")
    )
    assert result == {
        "contribution": D("4300.00"),
        "unallocated": D("2600.00"),
        "operating_profit": D("1700.00"),
    }


def test_weight_allocation_and_cent_remainder() -> None:
    """车费固定按1200/800分288/192，一元三单尾差稳定。"""
    assert allocate_money(D("480"), {"A": D("1200"), "B": D("800")}) == {
        "A": D("288"),
        "B": D("192"),
    }
    assert allocate_money(D("1"), {"C": D("1"), "B": D("1"), "A": D("1")}) == {
        "C": D(".33"),
        "B": D(".33"),
        "A": D(".34"),
    }


def test_unknown_or_overallocated_is_not_zero() -> None:
    """缺基数或分配超来源直接拒绝，不能得到伪完整利润。"""
    with pytest.raises(BusinessError):
        allocate_money(D("480"), {"A": D("0")})
    with pytest.raises(BusinessError):
        profit_rollup(D("100"), D("0"), D("0"), D("0"), D("10"), D("0"), D("11"))
