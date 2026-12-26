"""职责：成交快照、按批保留出库及取消未发货。"""

from decimal import Decimal

from apps.catalog.calculations import allocate_money, cents, nonnegative
from apps.catalog.models import PackagingVersion, Product
from apps.core.contracts import (
    BusinessError,
    CommandContext,
    bump_version,
    check_version,
    get_scoped,
    quantity,
    validate_fields,
)
from apps.inventory.models import Reservation, StockPosition
from apps.inventory.services import move_position

from .access import ensure_customer_access, ensure_order_access
from .models import Customer, SalesOrder, SalesOrderLine

MAX_LINE_QUANTITY = Decimal("999999999999.999999")
MAX_POSTING_AMOUNT = Decimal("9999999999999999.99")


def _posting_amount(value: Decimal) -> Decimal:
    """乘积与整单累计也须容纳于账本字段，避免单字段合规却溢出。"""
    if value > MAX_POSTING_AMOUNT:
        raise BusinessError("计算后的订单金额超出可录范围，请核对数量、单位和单价。", "amount_out_of_range")
    rounded = cents(value)
    if rounded > MAX_POSTING_AMOUNT:
        raise BusinessError("舍入后的订单金额超出可录范围。", "amount_out_of_range")
    return rounded


def customer_create(ctx: CommandContext, payload: dict) -> dict:
    """创建客户，不以电话作为唯一身份。"""
    validate_fields(payload, {"expected_version", "name", "phone"})
    name = str(payload.get("name", "")).strip()
    if not name:
        raise BusinessError("客户名称不能为空。")
    obj = Customer.objects.create(
        store=ctx.store, name=name, phone=str(payload.get("phone", "")), created_by_id=ctx.user.pk
    )
    return {"id": str(obj.id), "name": obj.name}


def order_create(ctx: CommandContext, payload: dict) -> dict:
    """记录合同、计价和包装快照；尚未签收不产生收入。"""
    validate_fields(
        payload,
        {
            "customer_id",
            "demand_area",
            "discount",
            "expected_version",
            "lines",
            "pricing_unit",
            "product_id",
            "quantity",
            "service_amount",
            "unit_price",
        },
    )
    customer = get_scoped(Customer, ctx, payload["customer_id"])
    ensure_customer_access(ctx, customer)
    line_fields = {"product_id", "quantity", "unit_price", "pricing_unit", "demand_area"}
    if "lines" in payload and line_fields.intersection(payload):
        raise BusinessError("多行订单不能同时提交顶层商品字段。")
    inputs = payload["lines"] if "lines" in payload else [payload]
    if not isinstance(inputs, list) or not 1 <= len(inputs) <= 100:
        raise BusinessError("订单至少一行，最多100行。")
    rows = []
    for data in inputs:
        if "lines" in payload:
            validate_fields(data, line_fields)
        product = get_scoped(Product, ctx, data["product_id"])
        amount = quantity(data["quantity"], product.quantity_step)
        price = nonnegative(data["unit_price"], 6)
        unit = data.get("pricing_unit", "piece")
        pack = (
            PackagingVersion.objects.filter(
                store=ctx.store, product=product, effective_date__lte=ctx.business_date
            )
            .order_by("-effective_date", "-created_at")
            .first()
        )
        snapshot = (
            {}
            if pack is None
            else {
                "id": str(pack.id),
                "pieces_per_box": pack.pieces_per_box,
                "area_per_piece": str(pack.area_per_piece)
                if pack.area_per_piece is not None
                else None,
                "area_basis": pack.area_basis,
            }
        )
        if unit == "piece":
            pricing = amount
        elif unit == "sqm" and pack and pack.area_per_piece:
            pricing = amount * pack.area_per_piece
        elif unit == "box" and pack:
            pricing = amount / pack.pieces_per_box
        else:
            raise BusinessError("计价单位或面积/箱规依据缺失。")
        if pricing > MAX_LINE_QUANTITY:
            raise BusinessError("换算后的计价数量超出可录范围，请核对箱规和面积。", "quantity_out_of_range")
        demand = (
            None if data.get("demand_area") in (None, "") else nonnegative(data["demand_area"], 6)
        )
        rows.append(
            dict(
                product=product,
                quantity=amount,
                unit_price=price,
                pricing_unit=unit,
                pricing_quantity=pricing,
                demand_area=demand,
                packaging_snapshot=snapshot,
                net_amount=_posting_amount(pricing * price),
            )
        )
    discount = nonnegative(payload.get("discount", "0"))
    gross = sum(row["net_amount"] for row in rows)
    if discount > gross:
        raise BusinessError("优惠不能超过商品金额。")
    shares = (
        allocate_money(discount, [row["net_amount"] for row in rows])
        if discount
        else [Decimal(0)] * len(rows)
    )
    service = nonnegative(payload.get("service_amount", "0"))
    order = SalesOrder.objects.create(
        store=ctx.store,
        customer=customer,
        number="XS-" + ctx.command_id.hex[:12].upper(),
        created_by_id=ctx.user.pk,
        service_amount=service,
        total_amount=_posting_amount(gross - discount + service),
        business_date=ctx.business_date,
    )
    ids = []
    for row, share in zip(rows, shares):
        row["net_amount"] -= share
        line = SalesOrderLine.objects.create(store=ctx.store, order=order, **row)
        ids.append(str(line.id))
    return {
        "id": str(order.id),
        "order_id": str(order.id),
        "line_ids": ids,
        "line_id": ids[0],
        "number": order.number,
        "total_amount": str(order.total_amount),
        "version": order.version,
        "status": order.status,
    }


def dispatch(ctx: CommandContext, payload: dict) -> dict:
    """将已保留商品转自有在途，发货不确认销售与成本。"""
    validate_fields(payload, {"driver_id", "expected_version", "line_id", "order_id", "quantity"})
    from apps.core.models import Membership
    from apps.delivery.models import Delivery

    order = get_scoped(SalesOrder, ctx, payload["order_id"])
    ensure_order_access(ctx, order)
    check_version(order, payload)
    if ctx.business_date < order.business_date:
        raise BusinessError("发货日期不能早于订单日期。", "date_conflict")
    line = get_scoped(SalesOrderLine, ctx, payload["line_id"])
    if line.order_id != order.id or order.status == "cancelled":
        raise BusinessError("订单行不属于当前可发货订单。")
    amount = quantity(payload["quantity"], line.product.quantity_step)
    reservations = list(
        Reservation.objects.select_for_update()
        .filter(store=ctx.store, line=line, quantity__gt=0)
        .order_by("position__layer__created_at", "position__layer_id", "id")
    )
    if sum(r.quantity for r in reservations) < amount:
        raise BusinessError("已保留数量不足，请先配货。", "stock_shortage", 409)
    driver_id = payload.get("driver_id") or None
    if (
        driver_id
        and not Membership.objects.filter(
            store=ctx.store, user_id=driver_id, role="driver", is_active=True
        ).exists()
    ):
        raise BusinessError("请选择本店有效司机。")
    delivery = Delivery.objects.create(
        store=ctx.store,
        order=order,
        line=line,
        driver_id=driver_id,
        quantity=amount,
        business_date=ctx.business_date,
        command_id=ctx.command_id,
    )
    left = amount
    for reservation in reservations:
        source = get_scoped(StockPosition, ctx, reservation.position_id)
        if source.value is None:
            raise BusinessError("采购成本待确认，当前不能出库。", "cost_unknown", 409)
        take = min(left, reservation.quantity)
        source.reserved_quantity -= take
        reservation.quantity -= take
        bump_version(reservation)
        move_position(ctx, source, take, "in_transit", "dispatch", line=line, delivery=delivery)
        left -= take
        if not left:
            break
    order.status = "in_transit"
    bump_version(order)
    bump_version(line)
    return {
        "id": str(delivery.id),
        "delivery_id": str(delivery.id),
        "quantity": str(amount),
        "status": delivery.status,
        "version": order.version,
    }


def cancel(ctx: CommandContext, payload: dict) -> dict:
    """取消未发合同并释放保留，已出库必须走退货处理。"""
    validate_fields(payload, {"expected_version", "order_id", "reason"})
    order = get_scoped(SalesOrder, ctx, payload["order_id"])
    ensure_order_access(ctx, order)
    check_version(order, payload)
    if ctx.business_date < order.business_date:
        raise BusinessError("取消日期不能早于订单日期。", "date_conflict")
    if order.deliveries.exists():
        raise BusinessError("已有配送，不能直接取消；请对未履约部分另行处理。")
    for reservation in (
        Reservation.objects.select_for_update()
        .filter(line__order=order, quantity__gt=0)
        .order_by("position_id", "id")
    ):
        position = get_scoped(StockPosition, ctx, reservation.position_id)
        position.reserved_quantity -= reservation.quantity
        reservation.quantity = 0
        bump_version(position)
        bump_version(reservation)
    order.status = "cancelled"
    bump_version(order)
    return {"id": str(order.id), "status": order.status, "version": order.version}


COMMANDS = {
    "customer.create": (customer_create, ("owner", "finance", "sales")),
    "order.create": (order_create, ("owner", "sales")),
    "order.dispatch": (dispatch, ("owner", "warehouse")),
    "order.cancel": (cancel, ("owner", "sales")),
}
