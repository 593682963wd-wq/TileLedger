"""毛利与加价及分值守恒回归。"""

from decimal import Decimal as D

import pytest

from apps.catalog.calculations import allocate_money, selling_price

pytestmark = pytest.mark.unit


def test_markup_differs_from_margin() -> None:
    """成本100的两种百分比有不同售价。"""
    assert selling_price(D(100), D("0.3"), "markup") == D("130.00")
    assert selling_price(D(100), D("0.3"), "margin") == D("142.86")


def test_cent_allocation_conserves_and_is_stable() -> None:
    """同权尾差按稳定次序，负差额沿相同路径。"""
    assert allocate_money(D(1), [D(1)] * 3) == [D("0.34"), D("0.33"), D("0.33")]
    assert allocate_money(D(-1), [D(1)] * 3) == [D("-0.34"), D("-0.33"), D("-0.33")]
