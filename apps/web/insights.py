"""职责：按门店和经办范围提供只读每日趋势及当前瓷砖库存。"""

from datetime import date, timedelta
from decimal import Decimal
from typing import Literal, TypedDict

from django.db.models import Count, Sum
from django.utils import timezone

from apps.core.models import AccountingPeriod, Membership
from apps.finance.models import MoneyEvent
from apps.inventory.models import StockPosition
from apps.sales.models import SalesEvent, SalesOrder

MAX_TREND_DAYS = 366
MONEY_ROLES = {"owner", "finance", "sales"}
INVENTORY_ROLES = MONEY_ROLES | {"warehouse"}
INVENTORY_LABELS = (
    ("saleable", "现在可以卖"),
    ("reserved", "已为客户留货"),
    ("in_transit", "正在送给客户"),
    ("transfer", "正在调往别的仓库"),
    ("inspection", "退回后等待检查"),
    ("damaged", "已经损坏"),
)


class DailyInsight(TypedDict):
    """每个业务日期的带符号净金额与实际登记事件数。"""

    date: str
    sales: str
    receipts: str
    sales_count: int
    receipt_count: int
    has_events: bool


class TrendTotals(TypedDict):
    """与每日图同范围的登记净额累计；受阻时空字符串表示未计算。"""

    sales: str
    receipts: str


class TrendInsight(TypedDict):
    """仅开放范围绘制每日图，未查询的登记状态明确返回未知。"""

    status: Literal["ready", "closed", "too_long", "forbidden", "invalid_range"]
    message: str
    days: list[DailyInsight]
    totals: TrendTotals
    event_count: int | None
    has_events: bool | None


class InventoryItem(TypedDict):
    """当前片数，不包含成本、价值或其它基础单位。"""

    key: str
    label: str
    quantity: str
    unit: str


class InventoryInsight(TypedDict):
    """库存永远标注查询当下，不能充当所选日期的历史库存。"""

    status: Literal["ready", "forbidden"]
    label: str
    as_of: str
    message: str
    items: list[InventoryItem]


class ShopInsights(TypedDict):
    """提供SSR图表所需的纯JSON字典，不携带ORM或Decimal对象。"""

    start: str
    end: str
    scope_label: str
    trend: TrendInsight
    inventory: InventoryInsight


def _build_trend(member: Membership, start: date, end: date) -> TrendInsight:
    """先验权限、跨度和封存边界，再读取开放日期事件；不写入业务表。"""
    result: TrendInsight = {
        "status": "ready",
        "message": "按业务日期展示已登记签收净额和收款减退款；空白日只表示没有登记，不代表没有生意。",
        "days": [],
        "totals": {"sales": "", "receipts": ""},
        "event_count": None,
        "has_events": None,
    }
    if not member.is_active or not member.user.is_active or member.role not in MONEY_ROLES:
        result["status"] = "forbidden"
        result["message"] = "当前岗位不能查看销售和收款变化。"
        return result
    day_count = (end - start).days + 1
    if day_count <= 0:
        result["status"] = "invalid_range"
        result["message"] = "开始日期不能晚于结束日期。"
        return result
    if day_count > MAX_TREND_DAYS:
        result["status"] = "too_long"
        result["message"] = "逐日变化最多展示366天，请缩小日期范围。"
        return result
    if AccountingPeriod.objects.filter(
        store_id=member.store_id,
        status="closed",
        month__range=(start.replace(day=1), end.replace(day=1)),
    ).exists():
        # 现有月快照没有逐日封存合同，不能用当前事件重建封存月份的曲线。
        result["status"] = "closed"
        result["message"] = "已封存月份请看月报，暂不能看逐日变化。"
        return result
    sales = SalesEvent.objects.filter(store_id=member.store_id, business_date__range=(start, end))
    receipts = MoneyEvent.objects.filter(
        store_id=member.store_id, business_date__range=(start, end), kind__in=["receipt", "refund"]
    )
    if member.role == "sales":
        # 与scope_objects的SalesOrder规则一致，独立限定经办人以避免视图循环导入。
        visible_orders = SalesOrder.objects.filter(store_id=member.store_id, created_by_id=member.user_id)
        sales = sales.filter(order_id__in=visible_orders.values("pk"))
        receipts = receipts.filter(order_id__in=visible_orders.values("pk"))
    sales_rows = {
        row["business_date"]: row
        for row in sales.values("business_date").annotate(amount=Sum("revenue"), count=Count("pk"))
    }
    receipt_rows = {
        row["business_date"]: row
        for row in receipts.values("business_date").annotate(amount=Sum("amount"), count=Count("pk"))
    }
    total_sales, total_receipts = Decimal("0.00"), Decimal("0.00")
    event_count = 0
    for offset in range(day_count):
        business_date = start + timedelta(days=offset)
        sales_row = sales_rows.get(business_date)
        receipt_row = receipt_rows.get(business_date)
        sale_amount = sales_row["amount"] if sales_row else Decimal("0.00")
        receipt_amount = receipt_row["amount"] if receipt_row else Decimal("0.00")
        sales_count = sales_row["count"] if sales_row else 0
        receipt_count = receipt_row["count"] if receipt_row else 0
        count = sales_count + receipt_count
        result["days"].append(
            {
                "date": business_date.isoformat(),
                "sales": f"{sale_amount:.2f}",
                "receipts": f"{receipt_amount:.2f}",
                "sales_count": sales_count,
                "receipt_count": receipt_count,
                "has_events": count > 0,
            }
        )
        total_sales += sale_amount
        total_receipts += receipt_amount
        event_count += count
    result["totals"] = {"sales": f"{total_sales:.2f}", "receipts": f"{total_receipts:.2f}"}
    result["event_count"] = event_count
    result["has_events"] = event_count > 0
    return result


def _build_inventory(member: Membership) -> InventoryInsight:
    """按当前物理去向汇总片数，与查货范围一致且不读取成本金额。"""
    result: InventoryInsight = {
        "status": "ready",
        "label": "现在的瓷砖库存",
        "as_of": timezone.localtime().isoformat(),
        "message": "现在的片数，不代表所选日期历史库存；不含洁具件数或平方米。",
        "items": [],
    }
    if not member.is_active or not member.user.is_active or member.role not in INVENTORY_ROLES:
        result["status"] = "forbidden"
        result["message"] = "当前岗位不能查看全店库存。"
        return result
    rows = {
        row["state"]: row
        for row in StockPosition.objects.filter(
            store_id=member.store_id,
            layer__batch__product__store_id=member.store_id,
            layer__batch__product__base_unit="片",
            state__in=[state for state, _ in INVENTORY_LABELS if state != "reserved"],
        )
        .values("state")
        .annotate(total=Sum("quantity"), reserved=Sum("reserved_quantity"))
    }
    saleable = rows.get("saleable", {})
    reserved = saleable.get("reserved", Decimal("0"))
    quantities = {
        key: rows.get(key, {}).get("total", Decimal("0"))
        for key, _ in INVENTORY_LABELS
    }
    quantities["saleable"] -= reserved
    quantities["reserved"] = reserved
    result["items"] = [
        {"key": key, "label": label, "quantity": format(quantities[key].normalize(), "f"), "unit": "片"}
        for key, label in INVENTORY_LABELS
    ]
    return result


def build_insights(
    member: Membership,
    start: date | None = None,
    end: date | None = None,
    *,
    days: int = 7,
) -> ShopInsights:
    """生成7/30天默认窗口或自定日期图表；闭期不画历史趋势，库存始终为现在。"""
    range_end = end if end is not None else timezone.localdate()
    default_days = days if days in {7, 30} else 7
    range_start = start if start is not None else range_end - timedelta(days=default_days - 1)
    if start is None and days not in {7, 30}:
        trend: TrendInsight = {
            "status": "invalid_range", "message": "首页仅支持最近7天或30天。", "days": [],
            "totals": {"sales": "", "receipts": ""}, "event_count": None, "has_events": None,
        }
    else:
        trend = _build_trend(member, range_start, range_end)
    return {
        "start": range_start.isoformat(),
        "end": range_end.isoformat(),
        "scope_label": "本人" if member.role == "sales" else "本店",
        "trend": trend,
        "inventory": _build_inventory(member),
    }
