"""职责：分次采购收货与迟到运费差额守恒。"""

from decimal import Decimal

from apps.catalog.calculations import allocate_money, cents, nonnegative
from apps.catalog.models import Product
from apps.core.contracts import (
    BusinessError,
    CommandContext,
    bump_version,
    check_version,
    get_scoped,
    quantity,
    validate_fields,
)
from apps.inventory.models import (
    CostLayer,
    PhysicalBatch,
    StockMovement,
    StockPosition,
    Warehouse,
)

from .models import CostAdjustment, PurchaseOrder, Receipt, Supplier


def supplier_create(ctx: CommandContext, payload: dict) -> dict:
    """建立最少供应商信息。"""
    validate_fields(payload, {"expected_version", "name"})
    name = str(payload.get("name", "")).strip()
    if not name:
        raise BusinessError("供应商名称不能为空。")
    obj = Supplier.objects.create(store=ctx.store, name=name)
    return {"id": str(obj.id), "name": obj.name}


def purchase_create(ctx: CommandContext, payload: dict) -> dict:
    """记录采购承诺，不将供应商在途当现货。"""
    validate_fields(
        payload, {"expected_version", "goods_amount", "product_id", "quantity", "supplier_id"}
    )
    supplier = get_scoped(Supplier, ctx, payload["supplier_id"])
    product = get_scoped(Product, ctx, payload["product_id"])
    amount = (
        None if payload.get("goods_amount") in (None, "") else nonnegative(payload["goods_amount"])
    )
    obj = PurchaseOrder.objects.create(
        store=ctx.store,
        supplier=supplier,
        product=product,
        quantity=quantity(payload["quantity"], product.quantity_step),
        goods_amount=amount,
        total_amount=amount,
    )
    return {"id": str(obj.id), "version": obj.version, "status": obj.status}


def receive(ctx: CommandContext, payload: dict) -> dict:
    """每次到货独立层，未知成本可记数量但不能假定零成本。"""
    validate_fields(
        payload,
        {
            "batch_code",
            "color_code",
            "expected_version",
            "freight_estimate",
            "goods_amount",
            "grade",
            "purchase_id",
            "quantity",
            "state",
            "unloading_amount",
            "warehouse_id",
        },
    )
    purchase = get_scoped(PurchaseOrder, ctx, payload["purchase_id"])
    check_version(purchase, payload)
    warehouse = get_scoped(Warehouse, ctx, payload["warehouse_id"])
    amount = quantity(payload["quantity"], purchase.product.quantity_step)
    if amount + purchase.received_quantity > purchase.quantity:
        raise BusinessError("累计收货不能超过采购合同数量。")
    goods = None
    if purchase.goods_amount is not None:
        prior = sum((x.goods_amount or Decimal(0)) for x in purchase.receipts.all())
        goods = (
            cents(purchase.goods_amount * (purchase.received_quantity + amount) / purchase.quantity)
            - prior
        )
    if payload.get("goods_amount") not in (None, ""):
        from apps.core.models import Membership

        role = Membership.objects.get(store=ctx.store, user_id=ctx.user.pk).role
        if role not in {"owner", "finance"}:
            raise BusinessError("当前角色不能修改采购成本。", "forbidden", 403)
        goods = nonnegative(payload["goods_amount"])
    if goods is not None and goods < 0:
        raise BusinessError("前次收货金额超过累计合同分摊，请核对采购差异。")
    if purchase.goods_amount is not None and goods is not None:
        prior = sum((row.goods_amount or Decimal(0)) for row in purchase.receipts.all())
        remaining = purchase.goods_amount - prior
        final_receipt = purchase.received_quantity + amount == purchase.quantity
        if goods > remaining or (final_receipt and goods != remaining):
            raise BusinessError(
                "收货货价必须与采购合同剩余金额一致；分次收货累计不得超合同，收齐时必须结清货价差额。",
                "purchase_amount_mismatch",
            )
    from apps.core.models import Membership

    role = Membership.objects.get(store=ctx.store, user_id=ctx.user.pk).role
    if role not in {"owner", "finance"} and any(
        key in payload for key in ("freight_estimate", "unloading_amount")
    ):
        raise BusinessError("当前角色不能登记采购费用。", "forbidden", 403)
    freight, unloading = (
        nonnegative(payload.get("freight_estimate", "0")),
        nonnegative(payload.get("unloading_amount", "0")),
    )
    if not payload.get("batch_code") or not payload.get("color_code"):
        raise BusinessError("收货必须明确物理批次及色号。")
    batch, _ = PhysicalBatch.objects.get_or_create(
        store=ctx.store,
        product=purchase.product,
        batch_code=payload["batch_code"],
        color_code=payload["color_code"],
        grade=payload.get("grade", "优等"),
    )
    receipt = Receipt.objects.create(
        store=ctx.store,
        purchase=purchase,
        quantity=amount,
        goods_amount=goods,
        freight_estimate=freight,
        unloading_amount=unloading,
        business_date=ctx.business_date,
        command_id=ctx.command_id,
    )
    cost = None if goods is None else goods + freight + unloading
    layer = CostLayer.objects.create(
        store=ctx.store,
        receipt=receipt,
        batch=batch,
        received_quantity=amount,
        total_cost=cost,
        cost_status="unknown" if goods is None else "estimated",
    )
    state = payload.get("state", "saleable")
    if state not in {"saleable", "inspection"}:
        raise BusinessError("收货状态仅可选择可售或待检。")
    position = StockPosition.objects.create(
        store=ctx.store, layer=layer, warehouse=warehouse, state=state, quantity=amount, value=cost
    )
    StockMovement.objects.create(
        store=ctx.store,
        target=position,
        quantity=amount,
        value=cost,
        kind="purchase_receive",
        business_date=ctx.business_date,
        command_id=ctx.command_id,
    )
    purchase.received_quantity += amount
    purchase.status = "received" if purchase.received_quantity == purchase.quantity else "partial"
    bump_version(purchase)
    return {
        "id": str(receipt.id),
        "receipt_id": str(receipt.id),
        "layer_id": str(layer.id),
        "batch_id": str(batch.id),
        "position_id": str(position.id),
        "quantity": str(amount),
        "cost_status": layer.cost_status,
        "version": purchase.version,
    }


def adjust_cost(ctx: CommandContext, payload: dict) -> dict:
    """按成本层当前去向分配差额，退回实物不重复分摊已售成本。"""
    validate_fields(payload, {"actual_freight", "expected_version", "receipt_id"})
    from apps.sales.models import SalesEvent

    receipt = get_scoped(Receipt, ctx, payload["receipt_id"])
    check_version(receipt, payload)
    layer = get_scoped(CostLayer, ctx, receipt.cost_layer.id)
    # 本命令按当前实物去向分配，不能把后续已售/退回成本写进更早日期。
    # 允许开放期补录，但涉及历史去向重算时必须先核对并改用当前调整日。
    if ctx.business_date < receipt.business_date or StockMovement.objects.filter(
        store=ctx.store, target__layer=layer, business_date__gt=ctx.business_date
    ).exists():
        raise BusinessError(
            "调整日期不能早于该收货层已登记的收货、流转或成本调整日期；请核对后在当前开放期登记差额。",
            "date_conflict",
        )
    if layer.total_cost is None:
        raise BusinessError("货价尚未确认，不能完成实际到货成本调整。")
    actual = nonnegative(payload["actual_freight"])
    previous = (
        receipt.actual_freight if receipt.actual_freight is not None else receipt.freight_estimate
    )
    delta = actual - previous
    positions = list(
        StockPosition.objects.select_for_update().filter(layer=layer, quantity__gt=0).order_by("id")
    )
    shares = allocate_money(delta, [p.quantity for p in positions])
    for position, share in zip(positions, shares):
        current_value = position.value
        if current_value is None:
            raise BusinessError("成本层含未确认价值，需先核验成本链。", "cost_unknown", 409)
        if current_value + share < 0:
            raise BusinessError("成本调整会造成负资产，需核验原费用。")
        position.value = current_value + share
        bump_version(position)
        StockMovement.objects.create(
            store=ctx.store,
            target=position,
            quantity=0,
            value=share,
            kind="cost_adjustment",
            business_date=ctx.business_date,
            command_id=ctx.command_id,
        )
        order_line = position.order_line
        if order_line is not None and position.state in {"sold", "loss"}:
            SalesEvent.objects.create(
                store=ctx.store,
                order=order_line.order,
                line=order_line,
                kind="cost_adjustment",
                business_date=ctx.business_date,
                cost=share if position.state == "sold" else 0,
                loss=share if position.state == "loss" else 0,
                command_id=ctx.command_id,
            )
    layer.total_cost += delta
    layer.cost_status = "confirmed"
    bump_version(layer)
    receipt.actual_freight = actual
    bump_version(receipt)
    adjustment = CostAdjustment.objects.create(
        store=ctx.store,
        receipt=receipt,
        amount=delta,
        business_date=ctx.business_date,
        command_id=ctx.command_id,
    )
    return {
        "id": str(adjustment.id),
        "receipt_id": str(receipt.id),
        "difference": str(delta),
        "version": receipt.version,
    }


COMMANDS = {
    "supplier.create": (supplier_create, ("owner", "finance")),
    "purchase.create": (purchase_create, ("owner", "finance")),
    "purchase.receive": (receive, ("owner", "finance", "warehouse")),
    "purchase.adjust-cost": (adjust_cost, ("owner", "finance")),
}
