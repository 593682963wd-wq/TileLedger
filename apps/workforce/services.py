"""职责：人员、车次作业及工资单次确认分配付款。"""

from collections.abc import Callable
from datetime import date
from decimal import Decimal

from apps.core.contracts import (
    BusinessError,
    CommandContext,
    bump_version,
    check_version,
    get_scoped,
    parse_decimal,
)
from apps.core.models import Membership
from apps.finance.models import CashAccount
from apps.finance.services import (
    FINANCE_ROLES,
    amount_input,
    check_source_date,
    post_money,
    required_text,
    restrict_fields,
    sum_amount,
)
from apps.workforce.models import (
    PayrollAllocation,
    PayrollPool,
    Trip,
    Worker,
    WorkOrder,
)


def parse_date(value: object) -> date:
    """解析明确业务日期，非法日期统一返回可恢复提示。"""
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise BusinessError("日期请按YYYY-MM-DD填写。") from exc


def create_worker(ctx: CommandContext, payload: dict) -> dict:
    """建立有版本的示例人员规则，未知规则保持未知。"""
    pay_type, policy = payload.get("pay_type", "unknown"), payload.get("piece_policy", "unknown")
    if pay_type not in {
        "monthly",
        "piece",
        "hourly",
        "family_estimate",
        "unknown",
    } or policy not in {"included", "additional", "unknown"}:
        raise BusinessError("请选择有效计薪类型和计件包含关系。")
    user_id = payload.get("user_id") or None
    if (
        user_id
        and not Membership.objects.filter(store=ctx.store, user_id=user_id, is_active=True).exists()
    ):
        raise BusinessError("只能绑定本店有效账号。")
    worker = Worker.objects.create(
        store=ctx.store,
        name=required_text(payload, "name", 80),
        pay_type=pay_type,
        piece_policy=policy,
        user_id=user_id,
    )
    return {"id": str(worker.id), "name": worker.name}


def create_trip(ctx: CommandContext, payload: dict) -> dict:
    """派车到多个订单，保留车辆来源未知并提示同日其它任务。"""
    from apps.sales.models import SalesOrder

    worker = get_scoped(Worker, ctx, payload.get("driver_id"))
    vehicle_type = payload.get("vehicle_type", "unknown")
    if vehicle_type not in {"unknown", "owned", "contractor", "driver_owned"}:
        raise BusinessError("请选择车辆来源。")
    ids = payload.get("order_ids")
    if (
        not isinstance(ids, list)
        or not ids
        or any(not isinstance(key, str) for key in ids)
        or len(set(ids)) != len(ids)
    ):
        raise BusinessError("请选择不重复的车次订单。")
    orders = [get_scoped(SalesOrder, ctx, key) for key in sorted(ids)]
    member = Membership.objects.get(store=ctx.store, user_id=ctx.user.pk, is_active=True)
    if member.role == "sales" and any(order.created_by_id != ctx.user.pk for order in orders):
        raise BusinessError("只能为本人负责的订单派车。", "forbidden", 403)
    if any(order.status in {"cancelled", "canceled"} for order in orders):
        raise BusinessError("已取消订单不能派工。")
    conflict = Trip.objects.filter(
        store=ctx.store, driver=worker, business_date=ctx.business_date
    ).exists()
    trip = Trip.objects.create(
        store=ctx.store,
        driver=worker,
        reference=required_text(payload, "reference", 100),
        vehicle_type=vehicle_type,
        business_date=ctx.business_date,
        notes=str(payload.get("notes", ""))[:500],
        command_id=ctx.command_id,
    )
    for order in orders:
        WorkOrder.objects.create(store=ctx.store, trip=trip, order=order, worker=worker)
    return {
        "id": str(trip.id),
        "status": trip.status,
        "warnings": ["该人员当日已有车次，请核对时间是否冲突。"] if conflict else [],
    }


def report_work(ctx: CommandContext, payload: dict) -> dict:
    """本人司机可提交实际作业证据，提交不确认工资或客户签收。"""
    work = get_scoped(WorkOrder, ctx, payload.get("work_order_id"))
    check_version(work, payload)
    member = Membership.objects.get(store=ctx.store, user_id=ctx.user.pk, is_active=True)
    if member.role == "driver" and work.worker.user_id != ctx.user.pk:
        raise BusinessError("只能提交分配给本人的任务。", "forbidden", 403)
    if work.status != "assigned":
        raise BusinessError("作业已提交，不能重复报工。")
    work.actual_quantity = parse_decimal(payload.get("actual_quantity"), positive=True)
    work.actual_unit = required_text(payload, "actual_unit", 30)
    work.evidence = required_text(payload, "evidence")
    work.status, work.service_date = "reported", ctx.business_date
    bump_version(work)
    return {"id": str(work.id), "status": work.status, "version": work.version}


def create_payroll(ctx: CommandContext, payload: dict) -> dict:
    """确认单一工资来源；月薪包含计件不能再新增另付工资。"""
    worker = get_scoped(Worker, ctx, payload.get("worker_id"))
    source_key, kind = required_text(payload, "source_key", 100), payload.get("kind")
    month = parse_date(payload.get("month"))
    if month.day != 1:
        raise BusinessError("工资所属月请填写当月第一天。")
    if payload.get("capitalized_amount") not in (None, "0", "0.00", 0):
        raise BusinessError("固定工资资本化尚未开放，不能自动提高经营利润。", "feature_disabled")
    if kind not in {"fixed", "additional", "estimate"}:
        raise BusinessError("请选择固定工资、实际另付或估算劳动价值。")
    if worker.pay_type == "unknown" or (kind == "fixed" and worker.pay_type != "monthly"):
        raise BusinessError("计薪规则尚未确认或与工资来源不符。")
    if kind == "additional" and worker.piece_policy != "additional":
        raise BusinessError("当前计件包含于固定工资或关系未确认，不能再形成另付应付。")
    if (kind == "estimate") != (worker.pay_type == "family_estimate"):
        raise BusinessError("家属估算劳动必须使用独立参考来源，不能冒充工资应付。")
    if PayrollPool.objects.filter(store=ctx.store, source_key=source_key).exists():
        raise BusinessError("该工资来源已登记。", "duplicate_source", 409)
    if (
        kind == "fixed"
        and PayrollPool.objects.filter(
            store=ctx.store, worker=worker, month=month, kind=kind
        ).exists()
    ):
        raise BusinessError("该人员本月固定工资已确认，不能重复创建。", "duplicate_source", 409)
    pool = PayrollPool.objects.create(
        store=ctx.store,
        worker=worker,
        source_key=source_key,
        month=month,
        business_date=ctx.business_date,
        amount=amount_input(payload.get("amount")),
        kind=kind,
        rule_snapshot={
            "pay_type": worker.pay_type,
            "piece_policy": worker.piece_policy,
            "worker_version": worker.version,
        },
        command_id=ctx.command_id,
    )
    return {"id": str(pool.id), "amount": str(pool.amount), "kind": kind}


def allocate_payroll(ctx: CommandContext, payload: dict) -> dict:
    """工资池分配累计不得超过来源，每个订单只登记一次归属。"""
    from apps.sales.models import SalesOrder

    pool = get_scoped(PayrollPool, ctx, payload.get("payroll_id"))
    check_version(pool, payload)
    check_source_date(ctx, pool.business_date, "工资确认")
    rows = payload.get("allocations")
    if not isinstance(rows, list) or not rows:
        raise BusinessError("请填写工资归属订单及金额。")
    allocated, total, parsed = sum_amount(pool.allocations.all()), Decimal(0), {}
    for row in rows:
        if not isinstance(row, dict):
            raise BusinessError("每项工资归属必须填写订单、金额和作业日期。")
        key = str(row.get("order_id"))
        if key in parsed or pool.allocations.filter(order__pk=key).exists():
            raise BusinessError(
                "同一工资来源对该订单已有归属，不能重复分配。", "already_allocated", 409
            )
        order = get_scoped(SalesOrder, ctx, key)
        check_source_date(ctx, order.business_date, "订单")
        amount, service_date = amount_input(row.get("amount")), parse_date(row.get("service_date"))
        parsed[key] = (order, amount, service_date)
        total += amount
    if allocated + total > pool.amount:
        raise BusinessError("工资归属总额超过来源工资池。", "allocation_exceeded")
    for order, amount, service_date in parsed.values():
        PayrollAllocation.objects.create(
            store=ctx.store,
            pool=pool,
            order=order,
            amount=amount,
            service_date=service_date,
            business_date=ctx.business_date,
            command_id=ctx.command_id,
        )
    bump_version(pool)
    return {
        "id": str(pool.id),
        "unallocated": str(pool.amount - allocated - total),
        "version": pool.version,
    }


def pay_payroll(ctx: CommandContext, payload: dict) -> dict:
    """工资实付只减少原来源应付与现金，估算价值禁止付款。"""
    pool = get_scoped(PayrollPool, ctx, payload.get("payroll_id"))
    check_version(pool, payload)
    check_source_date(ctx, pool.business_date, "工资确认")
    amount = amount_input(payload.get("amount"))
    if pool.kind == "estimate" or amount > pool.amount - pool.paid_amount:
        raise BusinessError("估算人工不可付款，或付款超过已确认工资未付余额。")
    account = get_scoped(CashAccount, ctx, payload.get("account_id"))
    event = post_money(
        ctx, account, -amount, "payroll_payment", required_text(payload, "evidence"), payroll=pool
    )
    pool.paid_amount += amount
    bump_version(pool)
    return {
        "id": str(event.id),
        "outstanding": str(pool.amount - pool.paid_amount),
        "version": pool.version,
    }


COMMANDS: dict[str, tuple[Callable[[CommandContext, dict], dict], tuple[str, ...]]] = {
    "worker.create": (create_worker, FINANCE_ROLES),
    "trip.create": (create_trip, (*FINANCE_ROLES, "sales")),
    "work.report": (report_work, (*FINANCE_ROLES, "driver")),
    "payroll.create": (create_payroll, FINANCE_ROLES),
    "payroll.allocate": (allocate_payroll, FINANCE_ROLES),
    "payroll.pay": (pay_payroll, FINANCE_ROLES),
}

COMMAND_FIELDS = {
    "worker.create": {"name", "pay_type", "piece_policy", "user_id"},
    "trip.create": {"driver_id", "vehicle_type", "reference", "order_ids", "notes"},
    "work.report": {"work_order_id", "actual_quantity", "actual_unit", "evidence"},
    "payroll.create": {"worker_id", "source_key", "month", "amount", "kind", "capitalized_amount"},
    "payroll.allocate": {"payroll_id", "allocations"},
    "payroll.pay": {"payroll_id", "account_id", "amount", "evidence"},
}


COMMANDS = {
    action: (restrict_fields(handler, COMMAND_FIELDS[action]), roles)
    for action, (handler, roles) in COMMANDS.items()
}
