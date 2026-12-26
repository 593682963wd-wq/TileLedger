"""固定供货换算与非法整片回归。"""

from decimal import Decimal as D

import pytest

from apps.catalog.calculations import supply_quantity
from apps.core.contracts import BusinessError, quantity

pytestmark = pytest.mark.unit


def test_35_sqm_keeps_demand_and_rounds_supply() -> None:
    """原始需求35平方米，不被补片改写。"""
    loose = supply_quantity(D(35), D("0.64"), D(0), 4)
    boxed = supply_quantity(D(35), D("0.64"), D(0), 4, True)
    assert loose == {
        "demand_area": "35",
        "quantity": 55,
        "supply_area": "35.20",
        "boxes": 13,
        "pieces": 3,
    }
    assert boxed["quantity"] == 56
    assert boxed["supply_area"] == "35.84"


@pytest.mark.parametrize("value", ["0.3", "NaN", "Infinity", "-1", "0"])
def test_whole_tile_rejects_invalid(value: str) -> None:
    """整片数量不允许小数、非有限或非正值。"""
    with pytest.raises(BusinessError):
        quantity(value, "1")


def test_weight_quantity_allows_product_step() -> None:
    """辅材公斤使用独立步长。"""
    assert quantity("0.125", "0.001") == D("0.125")
