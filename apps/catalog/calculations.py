"""职责：数量换算、价格及稳定尾差纯计算。"""

from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal

from apps.core.contracts import BusinessError, parse_decimal


def cents(value: Decimal) -> Decimal:
    """内部高精度计算结果只在过账边界舍入人民币分。"""
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def supply_quantity(
    demand: Decimal, area: Decimal, loss: Decimal, box: int, whole_box: bool = False
) -> dict:
    """需求面积独立保留，按明确损耗与箱规建议供货。"""
    if demand <= 0 or area <= 0 or loss < 0 or box < 1:
        raise BusinessError("需求、面积和箱规须为正数，损耗不得为负。")
    count = int((demand * (1 + loss) / area).to_integral_value(rounding=ROUND_CEILING))
    if whole_box:
        count = ((count + box - 1) // box) * box
    return {
        "demand_area": str(demand),
        "quantity": count,
        "supply_area": str(count * area),
        "boxes": count // box,
        "pieces": count % box,
    }


def selling_price(cost: Decimal, rate: Decimal, mode: str) -> Decimal:
    """区分成本加价率与销售毛利率。"""
    if cost < 0 or rate < 0 or mode not in {"markup", "margin"} or (mode == "margin" and rate >= 1):
        raise BusinessError("定价参数不合法。")
    return cents(cost * (1 + rate) if mode == "markup" else cost / (1 - rate))


def allocate_money(total: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """最大余数分配；并列按稳定输入顺序，允许负差额。"""
    if not weights or any(w < 0 for w in weights) or sum(weights) <= 0:
        raise BusinessError("分摊基数必须有明确正值。")
    sign = -1 if total < 0 else 1
    units = int(cents(abs(total)) * 100)
    raw = [Decimal(units) * w / sum(weights) for w in weights]
    floors = [int(x.to_integral_value(rounding=ROUND_FLOOR)) for x in raw]
    for i in sorted(range(len(raw)), key=lambda i: (-(raw[i] - floors[i]), i))[
        : units - sum(floors)
    ]:
        floors[i] += 1
    return [Decimal(v * sign) / 100 for v in floors]


def nonnegative(value: object, places: int = 2) -> Decimal:
    """校验外部金额，避免将负销售伪装冲销。"""
    result = parse_decimal(value, places=places)
    if result < 0:
        raise BusinessError("金额不得为负数。")
    return result
