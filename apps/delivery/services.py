"""职责：分次签收、损失、原价原成本退货及贷项。"""

from datetime import date
from decimal import Decimal

from django.db.models import F, Max, Sum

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
from apps.inventory.models import StockMovement, StockPosition
from apps.inventory.services import move_position
from apps.sales.models import SalesEvent, SalesOrder, SalesOrderLine

from .models import Delivery, ReceiptConfirmation, ReturnRecord


def _check_source_date(ctx: CommandContext, earliest: date, source: str) -> None:
    """业务日可以合法补录，但后续事件不得早于有明确凭据的源事件。"""
    if ctx.business_date < earliest:
        raise BusinessError(
            f"业务日期不能早于{source}日期（{earliest.isoformat()}）。", "date_conflict"
        )


def _locked_delivery(ctx: CommandContext, payload: dict) -> tuple:
    delivery = get_scoped(Delivery, ctx, payload["delivery_id"], lock=False)
    order = get_scoped(SalesOrder, ctx, delivery.order_id)
    line = get_scoped(SalesOrderLine, ctx, delivery.line_id)
    delivery = get_scoped(Delivery, ctx, delivery.id)
    check_version(delivery, payload)
    _check_source_date(ctx, delivery.business_date, "该次发货")
    return delivery, order, line


def _check_return_timeline(
    ctx: CommandContext, delivery: Delivery, amount: Decimal
) -> None:
    """按同次配送逐日可退数量核验补录，不借用未来签收或挤占既有后续退货。"""
    confirmed: dict[date, Decimal] = {
        row["business_date"]: row["total"]
        for row in ReceiptConfirmation.objects.filter(store=ctx.store, delivery=delivery)
        .values("business_date").annotate(total=Sum("quantity"))
    }
    returned: dict[date, Decimal] = {
        row["business_date"]: row["total"]
        for row in ReturnRecord.objects.filter(store=ctx.store, delivery=delivery)
        .values("business_date").annotate(total=Sum("quantity"))
    }
    balance = Decimal(0)
    for day in sorted(set(confirmed) | set(returned) | {ctx.business_date}):
        balance += confirmed.get(day, Decimal(0)) - returned.get(day, Decimal(0))
        if day == ctx.business_date:
            balance -= amount
        # 仅验证本次插入影响的区间；同日按业务日期累计，不凭录入先后猜时刻。
        if day >= ctx.business_date and balance < 0:
            raise BusinessError(
                "该业务日的已签收未退数量不足，或本次补录会占用已登记后续退货的来源；"
                "请核对签收、退货日期与数量。",
                "date_conflict",
            )


def _consume(
    ctx: CommandContext,
    delivery: Delivery,
    amount: Decimal,
    source_state: str,
    target_state: str,
    kind: str,
) -> list:
    sources = list(
        StockPosition.objects.select_for_update()
        .filter(store=ctx.store, delivery=delivery, state=source_state, quantity__gt=0)
        .order_by("layer__created_at", "layer_id", "id")
    )
    if sum(p.quantity for p in sources) < amount:
        raise BusinessError("该次配送剩余可处理数量不足。", "quantity_exceeded", 409)
    # 先固定本次实际消费的FIFO前缀；未用到的后续成本层不能阻挡合法补录。
    left = amount
    consumed: list[tuple[StockPosition, Decimal]] = []
    for source in sources:
        take = min(left, source.quantity)
        consumed.append((source, take))
        left -= take
        if not left:
            break
    if StockMovement.objects.filter(
        store=ctx.store, target__layer_id__in=[source.layer_id for source, _ in consumed],
        kind="cost_adjustment", business_date__gt=ctx.business_date,
    ).exists():
        raise BusinessError(
            "该成本层已有较晚日期的成本调整；较早签收或退货需要核对历史成本，请改用经核对的开放期日期。",
            "date_conflict",
        )
    return [move_position(ctx, source, take, target_state, kind) for source, take in consumed]


def confirm(ctx: CommandContext, payload: dict) -> dict:
    """以人工确认凭据承认已交付数量及原合同收入。"""
    validate_fields(payload, {"delivery_id", "evidence", "expected_version", "quantity"})
    delivery, order, line = _locked_delivery(ctx, payload)
    evidence = str(payload.get("evidence", "")).strip()
    if not evidence:
        raise BusinessError("请填写客户签收凭据或人工核验说明。")
    amount = quantity(payload["quantity"], line.product.quantity_step)
    if line.delivered_quantity + amount > line.quantity:
        raise BusinessError("签收累计超过合同商品数量。")
    positions = _consume(ctx, delivery, amount, "in_transit", "sold", "confirm")
    revenue = (
        cents(line.net_amount * (line.delivered_quantity + amount) / line.quantity)
        - line.recognized_amount
    )
    cost = sum(p.value for p in positions)
    SalesEvent.objects.create(
        store=ctx.store,
        order=order,
        line=line,
        kind="delivery_confirm",
        business_date=ctx.business_date,
        revenue=revenue,
        cost=cost,
        quantity=amount,
        command_id=ctx.command_id,
    )
    line.delivered_quantity += amount
    line.recognized_amount += revenue
    delivery.confirmed_quantity += amount
    delivery.status = (
        "completed"
        if delivery.confirmed_quantity + delivery.damaged_quantity == delivery.quantity
        else "partial"
    )
    bump_version(line)
    bump_version(delivery)
    complete = not order.lines.exclude(delivered_quantity=F("quantity")).exists()
    if complete and not order.service_confirmed:
        SalesEvent.objects.create(
            store=ctx.store,
            order=order,
            kind="service_complete",
            business_date=ctx.business_date,
            revenue=order.service_amount,
            command_id=ctx.command_id,
        )
        order.service_confirmed = True
    order.status = "delivered" if complete else "partial"
    bump_version(order)
    record = ReceiptConfirmation.objects.create(
        store=ctx.store,
        delivery=delivery,
        quantity=amount,
        evidence=evidence,
        business_date=ctx.business_date,
        command_id=ctx.command_id,
    )
    return {
        "id": str(record.id),
        "delivery_id": str(delivery.id),
        "quantity": str(amount),
        "status": delivery.status,
        "version": delivery.version,
    }


def damage(ctx: CommandContext, payload: dict) -> dict:
    """店主确认承担签前损失，剩余合同仍可免费补足。"""
    validate_fields(payload, {"delivery_id", "expected_version", "quantity", "reason"})
    delivery, order, line = _locked_delivery(ctx, payload)
    if not str(payload.get("reason", "")).strip():
        raise BusinessError("请填写损失责任与批准说明。")
    amount = quantity(payload["quantity"], line.product.quantity_step)
    positions = _consume(ctx, delivery, amount, "in_transit", "loss", "delivery_damage")
    SalesEvent.objects.create(
        store=ctx.store,
        order=order,
        line=line,
        kind="delivery_damage",
        business_date=ctx.business_date,
        loss=sum(p.value for p in positions),
        command_id=ctx.command_id,
    )
    delivery.damaged_quantity += amount
    delivery.status = (
        "completed"
        if delivery.confirmed_quantity + delivery.damaged_quantity == delivery.quantity
        else "exception"
    )
    bump_version(delivery)
    bump_version(order)
    return {"id": str(delivery.id), "status": delivery.status, "version": delivery.version}


def return_receive(ctx: CommandContext, payload: dict) -> dict:
    """原签收货退回待检，恢复现时原成本链，价款待独立贷项。"""
    validate_fields(payload, {"delivery_id", "expected_version", "quantity", "reason"})
    delivery, order, line = _locked_delivery(ctx, payload)
    amount = quantity(payload["quantity"], line.product.quantity_step)
    if not str(payload.get("reason", "")).strip():
        raise BusinessError("退货须有原因。")
    previous = ReturnRecord.objects.filter(delivery=delivery).aggregate(q=Sum("quantity"))[
        "q"
    ] or Decimal(0)
    if (
        previous + amount > delivery.confirmed_quantity
        or line.returned_quantity + amount > line.delivered_quantity
    ):
        raise BusinessError("不能超过原签收的未退数量。")
    _check_return_timeline(ctx, delivery, amount)
    positions = _consume(ctx, delivery, amount, "sold", "inspection", "return_receive")
    # 最后一份退价补齐此前按分舍入的尾差，固定为原成交分值。
    prior_amount = sum(
        ReturnRecord.objects.filter(delivery__line=line).values_list("amount", flat=True)
    )
    refund = (
        cents(line.net_amount * (line.returned_quantity + amount) / line.quantity) - prior_amount
    )
    record = ReturnRecord.objects.create(
        store=ctx.store,
        delivery=delivery,
        quantity=amount,
        amount=refund,
        reason=payload["reason"],
        business_date=ctx.business_date,
        command_id=ctx.command_id,
    )
    record.positions.set(positions)
    SalesEvent.objects.create(
        store=ctx.store,
        order=order,
        line=line,
        kind="return_receive",
        business_date=ctx.business_date,
        cost=-sum(p.value for p in positions),
        quantity=-amount,
        command_id=ctx.command_id,
    )
    line.returned_quantity += amount
    bump_version(line)
    bump_version(order)
    return {
        "id": str(record.id),
        "return_id": str(record.id),
        "status": record.status,
        "quantity": str(amount),
        "version": record.version,
    }


def return_inspect(ctx: CommandContext, payload: dict) -> dict:
    """完好回可售，破损退出资产进入原订单损失。"""
    validate_fields(payload, {"expected_version", "result", "return_id"})
    record = get_scoped(ReturnRecord, ctx, payload["return_id"])
    check_version(record, payload)
    _check_source_date(ctx, record.business_date, "退货入库")
    if record.status != "inspection":
        raise BusinessError("该退货已检验。", "state_conflict", 409)
    result = payload.get("result")
    if result not in {"saleable", "damaged"}:
        raise BusinessError("检验结果须为完好或破损。")
    for source in record.positions.select_for_update().filter(quantity__gt=0).order_by("id"):
        target = move_position(
            ctx,
            source,
            source.quantity,
            "saleable" if result == "saleable" else "loss",
            "return_inspect",
        )
        if result == "damaged":
            loss_value = target.value
            if loss_value is None:
                raise BusinessError("退货成本尚未确认，不能按零成本报损。", "cost_unknown", 409)
            SalesEvent.objects.create(
                store=ctx.store,
                order=record.delivery.order,
                line=record.delivery.line,
                kind="return_damage",
                business_date=ctx.business_date,
                loss=loss_value,
                command_id=ctx.command_id,
            )
    record.status = result
    bump_version(record)
    return {"id": str(record.id), "status": record.status, "version": record.version}


def return_credit(ctx: CommandContext, payload: dict) -> dict:
    """原价贷项一次冲收入；资金退款由财务独立核销。"""
    validate_fields(payload, {"expected_version", "return_id"})
    record = get_scoped(ReturnRecord, ctx, payload["return_id"], lock=False)
    order = get_scoped(SalesOrder, ctx, record.delivery.order_id)
    line = get_scoped(SalesOrderLine, ctx, record.delivery.line_id)
    record = get_scoped(ReturnRecord, ctx, record.id)
    check_version(record, payload)
    _check_source_date(ctx, record.business_date, "退货入库")
    if record.credited or record.status == "inspection":
        raise BusinessError("退货未检验或已经贷项。", "state_conflict", 409)
    # 原待检位置即使数量已转空仍保留；据其检验转出流水确认日期，不能用更新时间猜。
    inspected_on = StockMovement.objects.filter(
        store=ctx.store, source__in=record.positions.all(), kind="return_inspect"
    ).aggregate(latest=Max("business_date"))["latest"]
    if inspected_on is None:
        raise BusinessError("缺少退货检验流水，请核对原始记录后再退价。", "inspection_evidence_missing", 409)
    _check_source_date(ctx, inspected_on, "退货检验")
    if line.credited_amount + record.amount > line.recognized_amount:
        raise BusinessError("贷项超过原签收净商品金额。")
    SalesEvent.objects.create(
        store=ctx.store,
        order=order,
        line=line,
        kind="return_credit",
        business_date=ctx.business_date,
        revenue=-record.amount,
        command_id=ctx.command_id,
    )
    line.credited_quantity += record.quantity
    line.credited_amount += record.amount
    record.credited = True
    bump_version(line)
    bump_version(record)
    bump_version(order)
    return {
        "id": str(record.id),
        "amount": str(record.amount),
        "credited": True,
        "version": record.version,
    }


COMMANDS = {
    "delivery.confirm": (confirm, ("owner", "warehouse")),
    "delivery.damage": (damage, ("owner",)),
    "return.receive": (return_receive, ("owner", "warehouse")),
    "return.inspect": (return_inspect, ("owner", "warehouse")),
    "return.credit": (return_credit, ("owner", "finance")),
}
