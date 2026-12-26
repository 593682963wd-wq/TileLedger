"""职责：按事件读取订单贡献和期间来源消重报表。"""

from calendar import monthrange
from copy import deepcopy
from datetime import date
from decimal import Decimal
from uuid import UUID

from apps.core.contracts import BusinessError
from apps.core.models import AccountingPeriod, Store
from apps.delivery.models import ReturnRecord
from apps.finance.calculations import profit_rollup
from apps.finance.models import ExpenseAllocation, ExpenseSource, MoneyEvent
from apps.finance.services import sum_amount
from apps.sales.models import SalesEvent, SalesOrder
from apps.workforce.models import PayrollAllocation, PayrollPool


def _json_amounts(values: dict) -> dict:
    return {
        key: str(value) if isinstance(value, Decimal) else value for key, value in values.items()
    }


def order_summary(store: Store, order_id: UUID | str) -> dict:
    """返回门店内订单全周期分析；调用页面另验证成本查看角色。"""
    try:
        order = SalesOrder.objects.get(store=store, pk=order_id)
    except SalesOrder.DoesNotExist as exc:
        raise BusinessError("订单不存在或无权查看。", "not_found", 404) from exc
    events = SalesEvent.objects.filter(store=store, order=order)
    revenue, cost, loss = [sum_amount(events, field) for field in ("revenue", "cost", "loss")]
    expense = sum_amount(
        ExpenseAllocation.objects.filter(store=store, order=order, source__status="confirmed")
    )
    payroll = sum_amount(
        PayrollAllocation.objects.filter(store=store, order=order).exclude(pool__kind="estimate")
    )
    estimated = sum_amount(
        PayrollAllocation.objects.filter(store=store, order=order, pool__kind="estimate")
    )
    cash = MoneyEvent.objects.filter(store=store, order=order)
    net = sum_amount(cash.filter(kind__in=["receipt", "refund"]))
    credits = -sum_amount(events.filter(revenue__lt=0), "revenue")
    refunded = -sum_amount(cash.filter(kind="refund"))
    advance = max(net - revenue, Decimal(0))
    refundable = min(advance, max(credits - refunded, Decimal(0)))
    if order.status in {"cancelled", "canceled"}:
        refundable = advance
    contribution = revenue - cost - loss - expense - payroll
    warnings = [
        "订单贡献仅按已确认及已归属来源计算；未分摊费用和人工可能尚未完整。",
        "税处理尚未完成，不能作为税后净利润。",
    ]
    if ReturnRecord.objects.filter(store=store, delivery__order=order, credited=False).exists():
        warnings.append("已有退货入库，但退价尚未确认；当前收入与订单贡献仍待核对。")
    return _json_amounts(
        {
            "order_id": str(order.id),
            "number": order.number,
            "scope": "订单全周期",
            "revenue": revenue,
            "cost": cost,
            "loss": loss,
            "expense_allocated": expense,
            "payroll_allocated": payroll,
            "estimated_labor": estimated,
            "contribution": contribution,
            "reference_contribution": contribution - estimated,
            "net_receipts": net,
            "receivable": max(revenue - net, Decimal(0)),
            "advance": advance - refundable,
            "refundable": refundable,
            "contract_unfulfilled": Decimal(0) if order.status in {"cancelled", "canceled"}
            else max(order.total_amount - revenue - credits, Decimal(0)),
            "warnings": warnings,
        }
    )


def _months(start: date, end: date) -> set[str]:
    months = set()
    cursor = start.replace(day=1)
    while cursor <= end:
        months.add(cursor.isoformat()[:7])
        cursor = date(cursor.year + (cursor.month == 12), cursor.month % 12 + 1, 1)
    return months


def period_report(store: Store, start: date, end: date, *, prefer_snapshot: bool = True) -> dict:
    """闭期完整月只读封存快照；开放期按确认事件计算且明确当前完整性状态。"""
    from apps.inventory.models import CostLayer, StockPosition

    if start > end:
        raise BusinessError("开始日期不能晚于结束日期。")
    if prefer_snapshot:
        closed = list(
            AccountingPeriod.objects.filter(
                store=store,
                status="closed",
                month__range=(start.replace(day=1), end.replace(day=1)),
            ).order_by("month")
        )
        if closed:
            period = closed[0]
            month_end = period.month.replace(
                day=monthrange(period.month.year, period.month.month)[1]
            )
            if len(closed) != 1 or start != period.month or end != month_end:
                raise BusinessError(
                    "查询范围包含已封存账期，请按单个完整月份查看封存月报；不支持闭期部分日期或跨月拼接。",
                    "closed_report_range",
                    422,
                )
            snapshot = period.snapshot
            if (
                not snapshot
                or snapshot.get("start") != start.isoformat()
                or snapshot.get("end") != end.isoformat()
            ):
                raise BusinessError(
                    "封存快照的截止范围不完整，请由店主核对原封存记录。",
                    "snapshot_range_invalid",
                    409,
                )
            return deepcopy(snapshot)
    events = SalesEvent.objects.filter(store=store, business_date__range=(start, end))
    sources = ExpenseSource.objects.filter(store=store, business_date__range=(start, end))
    confirmed = sources.filter(status="confirmed")
    pools = PayrollPool.objects.filter(store=store, business_date__range=(start, end)).exclude(
        kind="estimate"
    )
    expenses = sum_amount(confirmed)
    payroll = sum_amount(pools)
    expense_allocated = sum_amount(
        ExpenseAllocation.objects.filter(store=store, source__in=confirmed, business_date__lte=end)
    )
    payroll_allocated = sum_amount(
        PayrollAllocation.objects.filter(store=store, pool__in=pools, business_date__lte=end)
    )
    revenue, cost, loss = [sum_amount(events, field) for field in ("revenue", "cost", "loss")]
    results = profit_rollup(
        revenue, cost, loss, expenses, payroll, expense_allocated, payroll_allocated
    )
    months = _months(start, end)
    warnings = []
    if not months.issubset(set(store.settings.get("payroll_complete_months", []))):
        warnings.append("工资来源池尚未确认完整，不能计算门店最终经营利润。")
    if not months.issubset(set(store.settings.get("expenses_complete_months", []))):
        warnings.append("期间费用登记尚未确认完整。")
    if sources.filter(status="pending").exists():
        warnings.append("存在金额待确认的费用来源，不能按零费用处理。")
    if CostLayer.objects.filter(store=store, total_cost__isnull=True).exists():
        warnings.append("存在成本未确认的收货层。")
    if StockPosition.objects.filter(
        store=store,
        state__in=["in_transit", "inspection", "damaged", "transfer"],
        quantity__gt=0,
    ).exists():
        warnings.append("存在在途、待检或破损待处理实物，请核对业务截止。")
    # 退货点收已恢复成本，检验完成不代表退价已批准；两者不能合成完整利润。
    # 与其他开放期提示一致，按当前待办状态复核；闭期继续只读取原封存快照。
    if ReturnRecord.objects.filter(store=store, credited=False).exists():
        warnings.append("已有退货入库，但退价尚未确认，不能计算门店最终经营利润。")
    complete = not warnings
    cash = MoneyEvent.objects.filter(store=store, business_date__range=(start, end))
    values = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "scope": "开放期确认日期事件；完整性按当前状态复核",
        "locked": False,
        "revenue": revenue,
        "cost": cost,
        "loss": loss,
        "expenses": expenses,
        "payroll": payroll,
        "allocated_expenses": expense_allocated,
        "allocated_payroll": payroll_allocated,
        **results,
        "customer_net_receipts": sum_amount(cash.filter(kind__in=["receipt", "refund"])),
        "cash_change": sum_amount(cash)
        if months.issubset(set(store.settings.get("cash_complete_months", [])))
        else None,
        "complete": complete,
        "warnings": warnings + ["原单金额经营试算，税处理未完成。"],
    }
    if not complete:
        values["operating_profit"] = None
    return _json_amounts(values)


def supplier_summary(store: Store, purchase_id: UUID | str) -> dict:
    """收货形成货款往来，合同预付单列；采购运输来源不重复计经营费用。"""
    from apps.purchasing.models import PurchaseOrder

    try:
        purchase = PurchaseOrder.objects.get(store=store, pk=purchase_id)
    except PurchaseOrder.DoesNotExist as exc:
        raise BusinessError("采购单不存在。", "not_found", 404) from exc
    receipts = purchase.receipts.all()
    paid = -sum_amount(
        MoneyEvent.objects.filter(store=store, purchase=purchase, kind="supplier_payment")
    )
    if receipts.filter(goods_amount__isnull=True).exists():
        return {"paid": str(paid), "payable": None, "prepaid": None, "warning": "收货价格待确认"}
    goods = sum_amount(receipts, "goods_amount")
    return _json_amounts(
        {
            "received_goods": goods,
            "paid": paid,
            "payable": max(goods - paid, Decimal(0)),
            "prepaid": max(paid - goods, Decimal(0)),
        }
    )
