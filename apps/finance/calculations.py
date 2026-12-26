"""职责：金额分摊和工资消重纯计算。"""

from decimal import ROUND_DOWN, Decimal

from apps.core.contracts import BusinessError, money, parse_decimal


def allocate_money(total: Decimal, weights: dict[str, Decimal]) -> dict[str, Decimal]:
    """最大余数法分配到分，同余数按稳定对象ID，保证来源金额守恒。"""
    if not weights or any(weight <= 0 for weight in weights.values()):
        raise BusinessError("请为每个订单填写已确认且大于零的分摊基数。")
    total = money(total)
    if total < 0:
        raise BusinessError("来源金额不能小于零。")
    denominator = sum(weights.values(), Decimal(0))
    raw = {key: total * weight / denominator for key, weight in weights.items()}
    result = {
        key: value.quantize(Decimal(".01"), rounding=ROUND_DOWN) for key, value in raw.items()
    }
    cents = int((total - sum(result.values())) * 100)
    for key in sorted(raw, key=lambda key: (-(raw[key] - result[key]), key))[:cents]:
        result[key] += Decimal(".01")
    return result


def profit_rollup(
    revenue: Decimal,
    cost: Decimal,
    loss: Decimal,
    expenses: Decimal,
    payroll: Decimal,
    allocated_expenses: Decimal,
    allocated_payroll: Decimal,
) -> dict[str, Decimal]:
    """从来源与订单两条路径计算并核对期间利润，分配不二次扣工资。"""
    values = [revenue, cost, loss, expenses, payroll, allocated_expenses, allocated_payroll]
    revenue, cost, loss, expenses, payroll, allocated_expenses, allocated_payroll = [
        parse_decimal(v) for v in values
    ]
    if allocated_expenses > expenses or allocated_payroll > payroll:
        raise BusinessError("分配金额超过来源池，请核对原始费用和工资。", "unbalanced")
    contribution = revenue - cost - loss - allocated_expenses - allocated_payroll
    unallocated = expenses - allocated_expenses + payroll - allocated_payroll
    return {
        "contribution": money(contribution),
        "unallocated": money(unallocated),
        "operating_profit": money(contribution - unallocated),
    }
