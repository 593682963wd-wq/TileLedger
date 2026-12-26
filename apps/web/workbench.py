"""职责：按可见订单生成只读待办及搜索投影。"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

from django.db.models import Count, Exists, F, OuterRef, Q, QuerySet, Subquery, Sum
from django.db.models.functions import Coalesce, Greatest
from django.urls import reverse

from apps.core.models import Membership
from apps.finance.models import MoneyEvent
from apps.inventory.models import StockPosition
from apps.sales.models import SalesEvent, SalesOrder, SalesOrderLine

ZERO = Decimal("0")
ORDER_LIMIT = 100


def visible_orders(member: Membership) -> QuerySet[SalesOrder]:
    """先限定本店和经办人；非销售查询岗位不获得订单。"""
    orders = SalesOrder.objects.filter(store=member.store)
    if member.role == "sales":
        return orders.filter(created_by=member.user)
    return orders if member.role in {"owner", "finance"} else orders.none()


@dataclass
class OrderProgress:
    """只存可展示金额、供货状态和白话进度，不携带成本或利润。"""

    receivable: Decimal = ZERO
    to_ship: bool = False
    progress: str = ""


def order_progress(member: Membership, orders: QuerySet[SalesOrder]) -> dict[UUID, OrderProgress]:
    """收入、收退款和在途分别分组，避免多张事件表联接造成金额乘积。"""
    # 即使调用方给出更宽的查询，也要重新交叉权限范围。
    allowed = visible_orders(member).filter(pk__in=orders.values("pk"))
    states = dict(allowed.values_list("pk", "status"))
    result = {key: OrderProgress() for key in states}
    revenues = dict(
        SalesEvent.objects.filter(store=member.store, order_id__in=allowed.values("pk"))
        .values("order_id").annotate(total=Sum("revenue")).values_list("order_id", "total")
    )
    receipts = dict(
        MoneyEvent.objects.filter(
            store=member.store, order_id__in=allowed.values("pk"), kind__in=("receipt", "refund")
        ).values("order_id").annotate(total=Sum("amount")).values_list("order_id", "total")
    )
    for key, row in result.items():
        # 合同余款未必已到应收时点，只有确认销售减去净收款才列待收款。
        row.receivable = max(revenues.get(key, ZERO) - receipts.get(key, ZERO), ZERO)
    lines = SalesOrderLine.objects.filter(
        store=member.store, order_id__in=allowed.values("pk"), product__store=member.store
    )
    transit = dict(
        StockPosition.objects.filter(
            store=member.store, state="in_transit", order_line_id__in=lines.values("pk")
        ).values("order_line_id").annotate(total=Sum("quantity"))
        .values_list("order_line_id", "total")
    )
    descriptions: dict[UUID, list[str]] = {key: [] for key in states}
    for line in lines.order_by("created_at", "pk").values(
        "pk", "order_id", "product__name", "product__base_unit", "quantity",
        "delivered_quantity", "returned_quantity",
    ):
        key = line["order_id"]
        in_transit = transit.get(line["pk"], ZERO)
        remaining = max(line["quantity"] - line["delivered_quantity"] - in_transit, ZERO)
        active = states[key] != "cancelled"
        result[key].to_ship |= active and remaining > ZERO
        unit = line["product__base_unit"]
        parts = [f"已签收{_quantity(line['delivered_quantity'])}{unit}"]
        if in_transit > ZERO:
            parts.append(f"在途{_quantity(in_transit)}{unit}")
        if active and remaining > ZERO:
            parts.append(f"待发{_quantity(remaining)}{unit}")
        # 退货只说明已退数量，不能把退回的货自动追加为补发任务。
        if line["returned_quantity"] > ZERO:
            parts.append(f"已退{_quantity(line['returned_quantity'])}{unit}")
        descriptions[key].append(f"{line['product__name']}：{'，'.join(parts)}")
    for key, row in result.items():
        row.progress = "；".join(descriptions[key]) or "暂无商品明细"
    return result


def _quantity(value: Decimal) -> str:
    """基础数量避免科学计数法，并保留公斤等非整数单位。"""
    return format(value.normalize(), "f")


def _balances(member: Membership, orders: QuerySet[SalesOrder]) -> QuerySet[SalesOrder]:
    """在数据库内独立汇总款项和待发数，不向首页传输全部历史单据。"""
    revenue = (
        SalesEvent.objects.filter(store=member.store, order_id=OuterRef("pk"))
        .values("order_id").annotate(total=Sum("revenue")).values("total")
    )
    receipts = (
        MoneyEvent.objects.filter(
            store=member.store, order_id=OuterRef("pk"), kind__in=("receipt", "refund"),
        ).values("order_id").annotate(total=Sum("amount")).values("total")
    )
    transit = (
        StockPosition.objects.filter(
            store=member.store, state="in_transit", order_line_id=OuterRef("pk"),
        ).values("order_line_id").annotate(total=Sum("quantity")).values("total")
    )
    unshipped = (
        SalesOrderLine.objects.filter(
            store=member.store, product__store=member.store, order_id=OuterRef("pk")
        ).filter(quantity__gt=F("delivered_quantity") + Coalesce(Subquery(transit), ZERO))
    )
    return orders.annotate(
        due=Greatest(
            Coalesce(Subquery(revenue), ZERO) - Coalesce(Subquery(receipts), ZERO), ZERO
        ),
        pending=Exists(unshipped) & ~Q(status="cancelled"),
    )


def _totals(orders: QuerySet[SalesOrder]) -> dict[str, Any]:
    """全部、待收与待发保持同一个查询快照，统计不受列表上限影响。"""
    return orders.aggregate(
        all=Count("pk"),
        to_collect=Count("pk", filter=Q(due__gt=ZERO)),
        to_ship=Count("pk", filter=Q(pending=True)),
        amount=Sum("due", default=ZERO),
    )


def build_workbench(member: Membership) -> dict[str, Any]:
    """仅返回本岗位的三个待办数字。"""
    totals = _totals(_balances(member, visible_orders(member)))
    return {
        "receivable_count": totals["to_collect"],
        "receivable_amount": f"{totals['amount']:.2f}",
        "dispatch_count": totals["to_ship"],
    }


def filter_orders(
    member: Membership, q: str = "", status: str = "all"
) -> tuple[list[SalesOrder], dict[UUID, OrderProgress], dict[str, Any]]:
    """搜索客户、电话和单号；筛选计数与当前搜索保持一致，最多投影100条。"""
    q = q.strip()[:120]
    status = status if status in {"all", "to_collect", "to_ship"} else "all"
    orders = visible_orders(member)
    if q:
        orders = orders.filter(
            Q(customer__name__icontains=q) | Q(customer__phone__icontains=q) | Q(number__icontains=q)
        )
    annotated = _balances(member, orders)
    totals = _totals(annotated)
    if status == "to_collect":
        orders = annotated.filter(Q(due__gt=ZERO))
    elif status == "to_ship":
        orders = annotated.filter(Q(pending=True))
    selected = list(
        orders.select_related("customer").order_by("-created_at", "-pk")[:ORDER_LIMIT]
    )
    # 只为实际展示的至多100单生成逐行进度文本。
    progress = order_progress(
        member, visible_orders(member).filter(pk__in=[order.pk for order in selected])
    )
    tabs = [
        {
            "label": label,
            "count": totals[value],
            "url": reverse("orders") + "?" + urlencode({"q": q, "status": value}),
            "active": value == status,
        }
        for value, label in [("all", "全部"), ("to_collect", "待收款"), ("to_ship", "待发货")]
    ]
    return selected, progress, {
        "q": q, "status": status, "tabs": tabs, "total": totals[status],
        "shown": len(selected), "limited": totals[status] > len(selected),
    }
