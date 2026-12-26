"""职责：资金和费用过账命令，外层统一事务。"""

from collections.abc import Callable
from datetime import date
from decimal import Decimal

from django.db.models import Min, QuerySet, Sum

from apps.core.contracts import (
    BusinessError,
    CommandContext,
    bump_version,
    check_version,
    get_scoped,
    parse_decimal,
)
from apps.core.models import AuditEvent, Membership
from apps.finance.calculations import allocate_money
from apps.finance.models import (
    CashAccount,
    ExpenseAllocation,
    ExpenseSource,
    MoneyEvent,
)

FINANCE_ROLES = ("owner", "finance")


def amount_input(value: object) -> Decimal:
    """外部金额必须精确到分且为正数。"""
    return parse_decimal(value, places=2, positive=True)


def required_text(payload: dict, key: str, maximum: int = 250) -> str:
    """拒绝空证据和越长标识，避免数据库异常掩盖输入错误。"""
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise BusinessError(f"请填写有效的{key}，长度不超过{maximum}。")
    return value.strip()


def sum_amount(queryset: QuerySet, field: str = "amount") -> Decimal:
    """空流水集合按已知零发生额求和，未知源金额另行标记。"""
    return queryset.aggregate(total=Sum(field))["total"] or Decimal("0.00")


def check_source_date(ctx: CommandContext, earliest: date, source: str) -> None:
    """允许开放期补录，但不能把后续动作登记在其业务来源之前。"""
    if ctx.business_date < earliest:
        raise BusinessError(f"业务日期不能早于{source}日期（{earliest.isoformat()}）。", "date_conflict")


def _check_cash_timeline(ctx: CommandContext, account: CashAccount, amount: Decimal) -> None:
    """补录支出后逐日余额仍须非负，不能借用未来到账填平历史透支。"""
    if amount >= 0:
        return
    daily = {
        row["business_date"]: row["total"]
        for row in MoneyEvent.objects.filter(store=ctx.store, account=account)
        .values("business_date").annotate(total=Sum("amount"))
    }
    balance = account.opening_balance
    for day in sorted(set(daily) | {ctx.business_date}):
        balance += daily.get(day, Decimal(0))
        if day == ctx.business_date:
            balance += amount
        if day >= ctx.business_date and balance < 0:
            raise BusinessError(
                "该业务日或之后已登记日期的账户余额不足；不能用未来到账支撑较早付款，请核对资金日期。",
                "insufficient_historical_funds",
            )


def post_money(
    ctx: CommandContext,
    account: CashAccount,
    amount: Decimal,
    kind: str,
    evidence: str,
    **references: object,
) -> MoneyEvent:
    """在已锁定账户写现金及关联来源，不确认收入或费用。"""
    if account.balance + amount < 0:
        raise BusinessError("账户余额不足，请核对真实到账和付款账户。", "insufficient_funds")
    _check_cash_timeline(ctx, account, amount)
    account.balance += amount
    bump_version(account)
    return MoneyEvent.objects.create(
        store=ctx.store,
        account=account,
        amount=amount,
        kind=kind,
        evidence=evidence,
        business_date=ctx.business_date,
        command_id=ctx.command_id,
        **references,
    )


def create_account(ctx: CommandContext, payload: dict) -> dict:
    """创建经营账户并保留已核对期初余额，期初不是收入。"""
    channel = payload.get("channel", "cash")
    if channel not in {"cash", "bank", "wechat"}:
        raise BusinessError("仅支持现金、门店银行和门店微信账户；司机代收未开放。")
    opening = parse_decimal(payload.get("opening_balance", "0"), places=2)
    if opening < 0:
        raise BusinessError("期初余额不能为负。")
    account = CashAccount.objects.create(
        store=ctx.store,
        name=required_text(payload, "name", 80),
        channel=channel,
        opening_balance=opening,
        balance=opening,
    )
    return {"id": str(account.id), "name": account.name, "balance": str(account.balance)}


def receive_payment(ctx: CommandContext, payload: dict) -> dict:
    """登记指定订单实收，预付款与尾款均不生成销售事件。"""
    from apps.sales.models import SalesEvent, SalesOrder

    order = get_scoped(SalesOrder, ctx, payload.get("order_id"))
    check_version(order, payload)
    check_source_date(ctx, order.business_date, "订单")
    member = Membership.objects.get(store=ctx.store, user_id=ctx.user.pk, is_active=True)
    if member.role == "sales" and order.created_by_id != ctx.user.pk:
        raise BusinessError("只能登记本人负责订单的收款。", "forbidden", 403)
    if order.status in {"cancelled", "canceled"}:
        raise BusinessError("已取消订单不能新增收款。")
    amount = amount_input(payload.get("amount"))
    net = sum_amount(
        MoneyEvent.objects.filter(store=ctx.store, order=order, kind__in=["receipt", "refund"])
    )
    credits = -sum_amount(
        SalesEvent.objects.filter(store=ctx.store, order=order, revenue__lt=0), "revenue"
    )
    if net + amount > order.total_amount - credits:
        raise BusinessError("收款超过该订单扣除已批准退价后的约定金额，请核对原始收款。")
    account = get_scoped(CashAccount, ctx, payload.get("account_id"))
    event = post_money(
        ctx, account, amount, "receipt", required_text(payload, "evidence"), order=order
    )
    bump_version(order)
    return {
        "id": str(event.id),
        "order_id": str(order.id),
        "amount": str(amount),
        "version": order.version,
    }


def refund_payment(ctx: CommandContext, payload: dict) -> dict:
    """只退已确认贷项形成的余额或已取消订单预收，拒绝超净实收。"""
    from apps.sales.models import SalesEvent, SalesOrder

    order = get_scoped(SalesOrder, ctx, payload.get("order_id"))
    check_version(order, payload)
    check_source_date(ctx, order.business_date, "订单")
    required_text(payload, "reason")
    if order.status in {"cancelled", "canceled"}:
        cancelled_on = AuditEvent.objects.filter(
            store=ctx.store, action="order.cancel", payload__entity_id=str(order.id)
        ).aggregate(day=Min("business_date"))["day"]
        if cancelled_on is not None:
            check_source_date(ctx, cancelled_on, "订单取消")
    amount = amount_input(payload.get("amount"))
    events = MoneyEvent.objects.filter(store=ctx.store, order=order)
    net = sum_amount(events.filter(kind__in=["receipt", "refund"]))
    credits = -sum_amount(
        SalesEvent.objects.filter(store=ctx.store, order=order, revenue__lt=0), "revenue"
    )
    already_refunded = -sum_amount(events.filter(kind="refund"))
    # 当前总额只约束累计退款；退款当日的销售/可退余额由下面的逐日重放核验。
    # 较晚新签收形成欠款，不应消灭较早日期原本合法的退款补录。
    permitted = max(net, Decimal(0))
    if order.status not in {"cancelled", "canceled"}:
        permitted = min(permitted, max(credits - already_refunded, Decimal(0)))
    if amount > permitted or amount > net:
        raise BusinessError(
            "退款超过已确认可退余额或实际净实收，请先完成退价贷项。", "refund_exceeded"
        )
    # 不只看当前总额：本次补录还不能挤占已登记后续退款的原收款或退价来源。
    receipt_days = {
        row["business_date"]: row["total"]
        for row in events.filter(kind="receipt").values("business_date").annotate(total=Sum("amount"))
    }
    refund_days = {
        row["business_date"]: -row["total"]
        for row in events.filter(kind="refund").values("business_date").annotate(total=Sum("amount"))
    }
    revenue_days: dict[date, Decimal] = {}
    credit_days: dict[date, Decimal] = {}
    for event in SalesEvent.objects.filter(store=ctx.store, order=order):
        revenue_days[event.business_date] = revenue_days.get(event.business_date, Decimal(0)) + event.revenue
        if event.revenue < 0:
            credit_days[event.business_date] = credit_days.get(event.business_date, Decimal(0)) - event.revenue
    refund_days[ctx.business_date] = refund_days.get(ctx.business_date, Decimal(0)) + amount
    running_net = running_revenue = running_credits = running_refunded = Decimal(0)
    for day in sorted(set(receipt_days) | set(refund_days) | set(revenue_days)):
        running_net += receipt_days.get(day, Decimal(0)) - refund_days.get(day, Decimal(0))
        running_revenue += revenue_days.get(day, Decimal(0))
        running_credits += credit_days.get(day, Decimal(0))
        running_refunded += refund_days.get(day, Decimal(0))
        if day < ctx.business_date or day not in refund_days:
            continue
        if (
            running_net < max(running_revenue, Decimal(0))
            or (order.status not in {"cancelled", "canceled"} and running_refunded > running_credits)
        ):
            raise BusinessError("该业务日或后续退款缺少当时已确认的收款、退价余额，请核对日期。", "refund_date_conflict")
    account = get_scoped(CashAccount, ctx, payload.get("account_id"))
    event = post_money(
        ctx, account, -amount, "refund", required_text(payload, "evidence"), order=order
    )
    bump_version(order)
    return {"id": str(event.id), "amount": str(amount), "version": order.version}


def transfer_payment(ctx: CommandContext, payload: dict) -> dict:
    """锁定两个经营账户并同时转出转入，资金总额不变。"""
    source_id, target_id = str(payload.get("from_account_id")), str(payload.get("to_account_id"))
    if source_id == target_id:
        raise BusinessError("转出和转入账户不能相同。")
    accounts = {key: get_scoped(CashAccount, ctx, key) for key in sorted([source_id, target_id])}
    amount, evidence = amount_input(payload.get("amount")), required_text(payload, "evidence")
    post_money(ctx, accounts[source_id], -amount, "transfer", evidence)
    post_money(ctx, accounts[target_id], amount, "transfer", evidence)
    return {"amount": str(amount), "status": "transferred"}


def create_expense(ctx: CommandContext, payload: dict) -> dict:
    """登记唯一确认费用或金额未知的待确认来源，垫付保留应付人。"""
    source_key = required_text(payload, "source_key", 100)
    if ExpenseSource.objects.filter(store=ctx.store, source_key=source_key).exists():
        raise BusinessError("该费用来源已登记，请勿重复确认。", "duplicate_source", 409)
    category = payload.get("category")
    if category not in {"transport", "rent", "fuel", "repair", "insurance", "other"}:
        raise BusinessError("请选择经营费用类型；采购成本请走采购成本调整。")
    status = payload.get("status", "pending")
    if status not in {"pending", "confirmed"}:
        raise BusinessError("费用状态只能是待确认或已确认。")
    amount = amount_input(payload.get("amount")) if status == "confirmed" else None
    source = ExpenseSource.objects.create(
        store=ctx.store,
        source_key=source_key,
        category=category,
        description=str(payload.get("description", ""))[:250],
        amount=amount,
        status=status,
        source_date=ctx.business_date,
        business_date=ctx.business_date,
        command_id=ctx.command_id,
        advanced_by=str(payload.get("advanced_by", ""))[:100],
    )
    return {
        "id": str(source.id),
        "status": source.status,
        "amount": str(amount) if amount is not None else None,
    }


def confirm_expense(ctx: CommandContext, payload: dict) -> dict:
    """将待确认来源正式确认一次，原始记录和确认动作可追溯。"""
    source = get_scoped(ExpenseSource, ctx, payload.get("expense_id"))
    check_version(source, payload)
    check_source_date(ctx, source.source_date or source.business_date, "费用来源")
    if source.status != "pending":
        raise BusinessError("该来源已确认，不能再次确认金额。")
    source.amount = amount_input(payload.get("amount"))
    source.status, source.business_date = "confirmed", ctx.business_date
    bump_version(source)
    return {"id": str(source.id), "amount": str(source.amount), "version": source.version}


def allocate_expense(ctx: CommandContext, payload: dict) -> dict:
    """保存费用分摊快照；再次分配拒绝，不能改变历史已确认结果。"""
    from apps.sales.models import SalesOrder

    source = get_scoped(ExpenseSource, ctx, payload.get("expense_id"))
    check_version(source, payload)
    check_source_date(ctx, source.business_date, "费用确认")
    if source.status != "confirmed" or source.amount is None:
        raise BusinessError("请先确认实际费用，未知金额不能按零分摊。")
    if source.allocations.exists():
        raise BusinessError("该来源已经分摊；不能重复分摊。", "already_allocated", 409)
    rows, method = payload.get("allocations"), payload.get("method", "manual")
    if (
        not isinstance(rows, list)
        or not rows
        or method not in {"manual", "weight", "volume", "hours", "distance"}
    ):
        raise BusinessError("请填写订单及分摊方式。")
    weights, orders = {}, {}
    for row in rows:
        if not isinstance(row, dict):
            raise BusinessError("每项分摊必须填写订单和基数。")
        key = str(row.get("order_id"))
        if key in weights:
            raise BusinessError("同一来源不能重复列入同一订单。")
        weights[key] = parse_decimal(row.get("basis"), positive=True)
        orders[key] = get_scoped(SalesOrder, ctx, key)
        check_source_date(ctx, orders[key].business_date, "订单")
    result = allocate_money(source.amount, weights)
    for key, amount in result.items():
        ExpenseAllocation.objects.create(
            store=ctx.store,
            source=source,
            order=orders[key],
            amount=amount,
            basis_snapshot={
                "method": method,
                "basis": str(weights[key]),
                "total_basis": str(sum(weights.values())),
            },
            business_date=ctx.business_date,
            command_id=ctx.command_id,
        )
    bump_version(source)
    return {
        "id": str(source.id),
        "allocations": {key: str(value) for key, value in result.items()},
        "version": source.version,
    }


def pay_expense(ctx: CommandContext, payload: dict) -> dict:
    """支付供应商或报销垫付人只结清原费用，不再次确认费用。"""
    source = get_scoped(ExpenseSource, ctx, payload.get("expense_id"))
    check_version(source, payload)
    check_source_date(ctx, source.business_date, "费用确认")
    amount = amount_input(payload.get("amount"))
    if (
        source.status != "confirmed"
        or source.amount is None
        or amount > source.amount - source.paid_amount
    ):
        raise BusinessError("付款超过该已确认费用的未付余额。")
    account = get_scoped(CashAccount, ctx, payload.get("account_id"))
    event = post_money(
        ctx,
        account,
        -amount,
        "reimbursement" if source.advanced_by else "expense_payment",
        required_text(payload, "evidence"),
        expense=source,
    )
    source.paid_amount += amount
    bump_version(source)
    return {
        "id": str(event.id),
        "outstanding": str(source.amount - source.paid_amount),
        "version": source.version,
    }


def pay_supplier(ctx: CommandContext, payload: dict) -> dict:
    """采购预付及分次付款绑定采购单，采购付款不直接形成销售成本。"""
    from apps.purchasing.models import PurchaseOrder

    purchase = get_scoped(PurchaseOrder, ctx, payload.get("purchase_id"))
    check_version(purchase, payload)
    amount = amount_input(payload.get("amount"))
    paid = -sum_amount(
        MoneyEvent.objects.filter(store=ctx.store, purchase=purchase, kind="supplier_payment")
    )
    if purchase.total_amount is None:
        raise BusinessError("采购金额尚未确认，暂不能登记付款。")
    if amount > purchase.total_amount - paid:
        raise BusinessError("付款超过采购单未付金额。")
    account = get_scoped(CashAccount, ctx, payload.get("account_id"))
    event = post_money(
        ctx,
        account,
        -amount,
        "supplier_payment",
        required_text(payload, "evidence"),
        purchase=purchase,
    )
    bump_version(purchase)
    return {
        "id": str(event.id),
        "outstanding": str(purchase.total_amount - paid - amount),
        "version": purchase.version,
    }


COMMANDS: dict[str, tuple[Callable[[CommandContext, dict], dict], tuple[str, ...]]] = {
    "cash-account.create": (create_account, FINANCE_ROLES),
    "payment.receive": (receive_payment, (*FINANCE_ROLES, "sales")),
    "payment.refund": (refund_payment, FINANCE_ROLES),
    "payment.transfer": (transfer_payment, FINANCE_ROLES),
    "supplier.pay": (pay_supplier, FINANCE_ROLES),
    "expense.create": (create_expense, FINANCE_ROLES),
    "expense.confirm": (confirm_expense, FINANCE_ROLES),
    "expense.allocate": (allocate_expense, FINANCE_ROLES),
    "expense.pay": (pay_expense, FINANCE_ROLES),
}

# 显式字段边界避免忽略误传的敏感字段；外层仍负责角色与事务。
COMMAND_FIELDS = {
    "cash-account.create": {"name", "channel", "opening_balance"},
    "payment.receive": {"order_id", "account_id", "amount", "evidence"},
    "payment.refund": {"order_id", "account_id", "amount", "evidence", "reason"},
    "payment.transfer": {"from_account_id", "to_account_id", "amount", "evidence"},
    "supplier.pay": {"purchase_id", "account_id", "amount", "evidence"},
    "expense.create": {"source_key", "category", "amount", "status", "description", "advanced_by"},
    "expense.confirm": {"expense_id", "amount"},
    "expense.allocate": {"expense_id", "allocations", "method"},
    "expense.pay": {"expense_id", "account_id", "amount", "evidence"},
}


def restrict_fields(
    handler: Callable[[CommandContext, dict], dict], fields: set[str]
) -> Callable[[CommandContext, dict], dict]:
    """给命令套上显式字段白名单，业务函数仍共享统一事务。"""

    def checked(ctx: CommandContext, payload: dict) -> dict:
        unexpected = set(payload) - fields - {"expected_version"}
        if unexpected:
            raise BusinessError("包含未开放字段，请刷新表单后重试。", "unexpected_fields")
        return handler(ctx, payload)

    return checked


COMMANDS = {
    action: (restrict_fields(handler, COMMAND_FIELDS[action]), roles)
    for action, (handler, roles) in COMMANDS.items()
}
