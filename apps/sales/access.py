"""职责：服务层销售本人订单与客户对象权限。"""

from apps.core.contracts import BusinessError, CommandContext
from apps.core.models import Membership

from .models import Customer, SalesOrder


def ensure_order_access(ctx: CommandContext, order: SalesOrder) -> None:
    """销售只能修改本人经办订单，门店管理角色保留既有范围。"""
    role = Membership.objects.get(store=ctx.store, user_id=ctx.user.pk, is_active=True).role
    if role == "sales" and order.created_by_id != ctx.user.pk:
        raise BusinessError("记录不存在或你没有查看权限。", "not_found", 404)


def ensure_customer_access(ctx: CommandContext, customer: Customer) -> None:
    """销售仅能使用本人创建或已有本人订单的客户，不能借开单越权。"""
    role = Membership.objects.get(store=ctx.store, user_id=ctx.user.pk, is_active=True).role
    if role != "sales":
        return
    if customer.created_by_id == ctx.user.pk:
        return
    if SalesOrder.objects.filter(
        store=ctx.store, customer=customer, created_by_id=ctx.user.pk
    ).exists():
        return
    raise BusinessError("记录不存在或你没有查看权限。", "not_found", 404)
