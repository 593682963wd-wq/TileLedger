"""职责：保留、成本位置转换与可重建库存流水。"""

from decimal import Decimal

from django.db.models import Sum

from apps.catalog.calculations import cents
from apps.core.contracts import (
    BusinessError,
    CommandContext,
    bump_version,
    check_version,
    get_scoped,
    quantity,
    validate_fields,
)

from .models import PhysicalBatch, Reservation, StockMovement, StockPosition, Warehouse


def warehouse_create(ctx: CommandContext, payload: dict) -> dict:
    """创建门店仓库或独立仓位。"""
    validate_fields(payload, {"expected_version", "name"})
    name = str(payload.get("name", "")).strip()
    if not name:
        raise BusinessError("仓位名称不能为空。")
    obj = Warehouse.objects.create(store=ctx.store, name=name)
    return {"id": str(obj.id), "name": obj.name}


def move_position(
    ctx: CommandContext,
    source: StockPosition,
    amount: Decimal,
    state: str,
    kind: str,
    *,
    line=None,
    delivery=None,
    warehouse=None,
) -> StockPosition:
    """在锁内拆分来源，最后一份承接分值尾差；不产生第二份货。"""
    # 退货已由配送域核验逐日累计签收/退回，允许合法历史补录；当前位置是
    # 录入顺序拆分的成本链，不把其生成日误当作这一片砖唯一的实际签收日。
    if kind != "return_receive" and source.incoming.filter(
        quantity__gt=0, business_date__gt=ctx.business_date
    ).exists():
        raise BusinessError("业务日期不能早于该批实物进入当前位置的日期。", "date_conflict")
    if amount <= 0 or amount > source.quantity - source.reserved_quantity:
        raise BusinessError("可移动库存不足。", "stock_shortage", 409)
    source_value = source.value
    value = (
        None
        if source_value is None
        else (
            source_value
            if amount == source.quantity
            else cents(source_value * amount / source.quantity)
        )
    )
    source.quantity -= amount
    if source_value is not None and value is not None:
        source.value = source_value - value
    bump_version(source)
    target = StockPosition.objects.create(
        store=ctx.store,
        layer=source.layer,
        warehouse=warehouse or source.warehouse,
        state=state,
        quantity=amount,
        value=value,
        order_line=line if line is not None else source.order_line,
        delivery=delivery if delivery is not None else source.delivery,
    )
    StockMovement.objects.create(
        store=ctx.store,
        source=source,
        target=target,
        quantity=amount,
        value=value,
        kind=kind,
        business_date=ctx.business_date,
        command_id=ctx.command_id,
    )
    return target


def reserve(ctx: CommandContext, payload: dict) -> dict:
    """限定物理批次，批次内FIFO保留，杜绝跨色号静默配货。"""
    validate_fields(
        payload, {"batch_id", "expected_version", "line_id", "quantity", "warehouse_id"}
    )
    from apps.sales.models import SalesOrder, SalesOrderLine

    line = get_scoped(SalesOrderLine, ctx, payload["line_id"], lock=False)
    order = get_scoped(SalesOrder, ctx, line.order_id)
    from apps.sales.access import ensure_order_access

    ensure_order_access(ctx, order)
    line = get_scoped(SalesOrderLine, ctx, line.id)
    check_version(line, payload)
    if order.status == "cancelled":
        raise BusinessError("订单已取消。")
    if ctx.business_date < order.business_date:
        raise BusinessError("配货日期不能早于订单日期。", "date_conflict")
    batch = get_scoped(PhysicalBatch, ctx, payload["batch_id"])
    warehouse = get_scoped(Warehouse, ctx, payload["warehouse_id"])
    if batch.product_id != line.product_id:
        raise BusinessError("批次商品与订单不一致。")
    amount = quantity(payload["quantity"], line.product.quantity_step)
    held = line.reservations.aggregate(q=Sum("quantity"))["q"] or Decimal(0)
    transit = StockPosition.objects.filter(order_line=line, state="in_transit").aggregate(
        q=Sum("quantity")
    )["q"] or Decimal(0)
    if amount + held + transit + line.delivered_quantity > line.quantity:
        raise BusinessError("保留数量超过尚未交付的合同数量。")
    existing_batches = set(
        Reservation.objects.filter(line=line, quantity__gt=0).values_list(
            "position__layer__batch_id", flat=True
        )
    )
    existing_batches.update(
        StockPosition.objects.filter(order_line=line, quantity__gt=0)
        .exclude(state="loss")
        .values_list("layer__batch_id", flat=True)
    )
    if existing_batches and batch.id not in existing_batches:
        raise BusinessError("本行已有批次承诺，混批请另开有明确说明的订单行。")
    positions = list(
        StockPosition.objects.select_for_update()
        .filter(
            store=ctx.store,
            layer__batch=batch,
            warehouse=warehouse,
            state="saleable",
            quantity__gt=0,
        )
        .exclude(id__in=StockMovement.objects.filter(
            store=ctx.store, quantity__gt=0, business_date__gt=ctx.business_date,
        ).values("target_id"))
        .order_by("layer__created_at", "layer_id", "created_at", "id")
    )
    if sum(p.quantity - p.reserved_quantity for p in positions) < amount:
        raise BusinessError("该批次可承诺库存不足。", "stock_shortage", 409)
    left = amount
    for position in positions:
        take = min(left, position.quantity - position.reserved_quantity)
        if take:
            Reservation.objects.create(store=ctx.store, line=line, position=position, quantity=take)
            position.reserved_quantity += take
            bump_version(position)
            left -= take
        if not left:
            break
    bump_version(line)
    return {"line_id": str(line.id), "reserved_quantity": str(amount), "version": line.version}


COMMANDS = {
    "warehouse.create": (warehouse_create, ("owner", "warehouse")),
    "inventory.reserve": (reserve, ("owner", "sales", "warehouse")),
}


def transfer(ctx: CommandContext, payload: dict) -> dict:
    """可用库存转调拨在途，保留原成本层且不生成销售。"""
    validate_fields(payload, {"destination_id", "expected_version", "position_id", "quantity"})
    from .models import StockTransfer

    source = get_scoped(StockPosition, ctx, payload["position_id"])
    check_version(source, payload)
    destination = get_scoped(Warehouse, ctx, payload["destination_id"])
    if source.state != "saleable" or source.warehouse_id == destination.id:
        raise BusinessError("请选择可售货及不同的目的仓。")
    amount = quantity(payload["quantity"], source.layer.batch.product.quantity_step)
    target = move_position(ctx, source, amount, "transfer", "transfer_dispatch")
    record = StockTransfer.objects.create(
        store=ctx.store,
        source_position=source,
        transit_position=target,
        destination=destination,
        quantity=amount,
        business_date=ctx.business_date,
        command_id=ctx.command_id,
    )
    return {
        "id": str(record.id),
        "status": record.status,
        "quantity": str(amount),
        "version": record.version,
    }


def receive_transfer(ctx: CommandContext, payload: dict) -> dict:
    """分次调拨验收；损坏保持待检，不能自动当可售货。"""
    validate_fields(payload, {"expected_version", "quantity", "result", "transfer_id"})
    from .models import StockTransfer

    record = get_scoped(StockTransfer, ctx, payload["transfer_id"])
    check_version(record, payload)
    if ctx.business_date < record.business_date:
        raise BusinessError("调拨验收日期不能早于调拨发出日期。", "date_conflict")
    source = get_scoped(StockPosition, ctx, record.transit_position_id)
    amount = quantity(payload["quantity"], source.layer.batch.product.quantity_step)
    result = payload.get("result", "saleable")
    if result not in {"saleable", "inspection"}:
        raise BusinessError("调拨收货可选完好或待检。")
    move_position(ctx, source, amount, result, "transfer_receive", warehouse=record.destination)
    record.received_quantity += amount
    record.status = "completed" if record.received_quantity == record.quantity else "partial"
    bump_version(record)
    return {
        "id": str(record.id),
        "status": record.status,
        "received_quantity": str(record.received_quantity),
        "version": record.version,
    }


COMMANDS.update(
    {
        "inventory.transfer": (transfer, ("owner", "warehouse")),
        "inventory.receive-transfer": (receive_transfer, ("owner", "warehouse")),
    }
)
