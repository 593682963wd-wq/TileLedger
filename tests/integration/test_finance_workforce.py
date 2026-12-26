"""PostgreSQL资金工资来源及期间利润回归。"""

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from django.contrib.auth import get_user_model

from apps.core.commands import execute_command
from apps.core.contracts import BusinessError
from apps.core.models import Membership, Store
from apps.finance.models import CashAccount, ExpenseSource, MoneyEvent
from apps.reporting.selectors import order_summary, period_report
from apps.sales.models import Customer, SalesEvent, SalesOrder
from apps.workforce.models import PayrollPool

pytestmark = [pytest.mark.django_db, pytest.mark.integration]
DAY = date(2026, 10, 5)


@pytest.fixture
def finance_env() -> tuple:
    """所有案例各自使用隔离虚构门店，永不导入真实账本。"""
    user = get_user_model().objects.create_user(username="finance-owner")
    store = Store.objects.create(name="财务回归虚构店", is_demo=True)
    Membership.objects.create(store=store, user=user, role="owner")
    customer = Customer.objects.create(store=store, name="虚构客户", phone="")
    order = SalesOrder.objects.create(
        store=store,
        customer=customer,
        number="FIN-A",
        total_amount="4000",
        created_by=user,
        business_date=DAY,
    )
    return user, store, order


def command(env: tuple, action: str, payload: dict, command_id: object = None) -> dict:
    """调用与页面同一命令入口验证权限、事务和幂等。"""
    user, store, _ = env
    return execute_command(user, store.id, action, command_id or uuid4(), DAY, payload)["result"]


def account(env: tuple, opening: str = "0") -> str:
    """建立隔离示例资金账户。"""
    return command(
        env,
        "cash-account.create",
        {"name": "虚构现金", "channel": "cash", "opening_balance": opening},
    )["id"]


def test_s01_receipts_refund_and_no_income_from_cash(finance_env: tuple) -> None:
    """实收1000+3000−256=3744；收入只读签收/贷项事件。"""
    _, store, order = finance_env
    aid = account(finance_env)
    cmd_id = uuid4()
    payload = {
        "order_id": str(order.id),
        "account_id": aid,
        "amount": "1000",
        "evidence": "虚构预付款凭据",
    }
    first = command(finance_env, "payment.receive", payload, cmd_id)
    assert command(finance_env, "payment.receive", payload, cmd_id) == first
    assert not SalesEvent.objects.exists()
    assert order_summary(store, order.id)["advance"] == "1000.00"
    SalesEvent.objects.create(
        store=store,
        order=order,
        kind="delivery",
        business_date=DAY,
        revenue="4000",
        command_id=uuid4(),
    )
    command(finance_env, "payment.receive", {**payload, "amount": "3000"})
    with pytest.raises(BusinessError):
        command(finance_env, "payment.refund", {**payload, "amount": "256", "reason": "未贷项"})
    SalesEvent.objects.create(
        store=store,
        order=order,
        kind="credit",
        business_date=DAY,
        revenue="-256",
        command_id=uuid4(),
    )
    command(finance_env, "payment.refund", {**payload, "amount": "256", "reason": "批准退4片"})
    result = order_summary(store, order.id)
    assert result["net_receipts"] == result["revenue"] == "3744.00"
    assert (
        Decimal(result["receivable"])
        == Decimal(result["advance"])
        == Decimal(result["refundable"])
        == 0
    )
    assert period_report(store, DAY, DAY)["operating_profit"] is None
    assert period_report(store, DAY, DAY)["cash_change"] is None
    with pytest.raises(BusinessError):
        command(finance_env, "payment.receive", {**payload, "amount": "1"})
    with pytest.raises(BusinessError):
        command(finance_env, "payment.refund", {**payload, "amount": "1", "reason": "超退"})


def test_w01_allocation_and_payment_do_not_duplicate_expenses(finance_env: tuple) -> None:
    """W01未付、已付利润均为1700，工资归属后仍只有6800来源。"""
    _, store, order = finance_env
    store.settings = {
        "payroll_complete_months": ["2026-10"],
        "expenses_complete_months": ["2026-10"],
    }
    store.save()
    SalesEvent.objects.create(
        store=store,
        order=order,
        kind="delivery",
        business_date=DAY,
        revenue="30000",
        cost="18000",
        loss="300",
        command_id=uuid4(),
    )
    aid = account(finance_env, "20000")
    worker = command(
        finance_env,
        "worker.create",
        {"name": "虚构月薪工", "pay_type": "monthly", "piece_policy": "included"},
    )
    pool = command(
        finance_env,
        "payroll.create",
        {
            "worker_id": worker["id"],
            "source_key": "W01-payroll",
            "month": "2026-10-01",
            "amount": "6800",
            "kind": "fixed",
        },
    )
    command(
        finance_env,
        "payroll.allocate",
        {
            "payroll_id": pool["id"],
            "allocations": [
                {"order_id": str(order.id), "amount": "6200", "service_date": str(DAY)}
            ],
        },
    )
    expense = command(
        finance_env,
        "expense.create",
        {
            "source_key": "W01-transport",
            "category": "transport",
            "amount": "1200",
            "status": "confirmed",
        },
    )
    command(
        finance_env,
        "expense.allocate",
        {"expense_id": expense["id"], "allocations": [{"order_id": str(order.id), "basis": "1"}]},
    )
    command(
        finance_env,
        "expense.create",
        {"source_key": "W01-rent", "category": "rent", "amount": "2000", "status": "confirmed"},
    )
    before = period_report(store, DAY, DAY)
    assert before["contribution"] == "4300.00"
    assert before["operating_profit"] == "1700.00"
    command(
        finance_env,
        "payroll.pay",
        {"payroll_id": pool["id"], "account_id": aid, "amount": "6800", "evidence": "虚构工资付款"},
    )
    after = period_report(store, DAY, DAY)
    assert after["operating_profit"] == "1700.00"
    assert PayrollPool.objects.count() == 1
    assert CashAccount.objects.get(pk=aid).balance == Decimal("13200")
    with pytest.raises(BusinessError):
        command(
            finance_env,
            "payroll.create",
            {
                "worker_id": worker["id"],
                "source_key": "W01-piece",
                "month": "2026-10-01",
                "amount": "100",
                "kind": "additional",
            },
        )


def test_x02_advance_reimbursement_once(finance_env: tuple) -> None:
    """老板垫80先只形成应付，报销80后费用仍80、现金减80。"""
    aid = account(finance_env, "100")
    expense = command(
        finance_env,
        "expense.create",
        {
            "source_key": "X02",
            "category": "transport",
            "amount": "80",
            "status": "confirmed",
            "advanced_by": "虚构老板",
        },
    )
    assert not MoneyEvent.objects.exists()
    assert ExpenseSource.objects.get(pk=expense["id"]).paid_amount == 0
    command(
        finance_env,
        "expense.pay",
        {"expense_id": expense["id"], "account_id": aid, "amount": "80", "evidence": "虚构报销"},
    )
    source = ExpenseSource.objects.get(pk=expense["id"])
    assert source.amount == source.paid_amount == Decimal("80")
    assert CashAccount.objects.get(pk=aid).balance == Decimal("20")
    with pytest.raises(BusinessError):
        command(
            finance_env,
            "expense.pay",
            {"expense_id": expense["id"], "account_id": aid, "amount": "80", "evidence": "重复"},
        )


def test_transfer_conserves_cash_and_cross_store_rejected(finance_env: tuple) -> None:
    """内部转账两端守恒、拒绝跨店引用并且失败无半扣。"""
    _, store, _ = finance_env
    aid, bid = account(finance_env, "100"), account(finance_env)
    command(
        finance_env,
        "payment.transfer",
        {"from_account_id": aid, "to_account_id": bid, "amount": "30", "evidence": "虚构转账"},
    )
    assert CashAccount.objects.get(pk=aid).balance == Decimal("70")
    assert CashAccount.objects.get(pk=bid).balance == Decimal("30")
    other = Store.objects.create(name="另一虚构门店")
    foreign = CashAccount.objects.create(store=other, name="外店", channel="cash")
    with pytest.raises(BusinessError):
        command(
            finance_env,
            "payment.transfer",
            {
                "from_account_id": aid,
                "to_account_id": str(foreign.id),
                "amount": "30",
                "evidence": "不允许",
            },
        )
    assert CashAccount.objects.get(pk=aid).balance == Decimal("70")
    assert sum(MoneyEvent.objects.filter(store=store).values_list("amount", flat=True)) == 0


def test_expense_confirmation_and_stable_allocation(finance_env: tuple) -> None:
    """待确认费用不按零处理；确认480后分配288/192且不可重复归属。"""
    user, store, order = finance_env
    second = SalesOrder.objects.create(
        store=store,
        customer=order.customer,
        number="FIN-B",
        total_amount="2000",
        created_by=user,
        business_date=DAY,
    )
    expense = command(
        finance_env,
        "expense.create",
        {"source_key": "S01-trip", "category": "transport", "status": "pending"},
    )
    assert ExpenseSource.objects.get(pk=expense["id"]).amount is None
    assert any("待确认" in item for item in period_report(store, DAY, DAY)["warnings"])
    allocation = {
        "expense_id": expense["id"],
        "method": "weight",
        "allocations": [
            {"order_id": str(order.id), "basis": "1200"},
            {"order_id": str(second.id), "basis": "800"},
        ],
    }
    with pytest.raises(BusinessError):
        command(finance_env, "expense.allocate", allocation)
    command(finance_env, "expense.confirm", {"expense_id": expense["id"], "amount": "480"})
    result = command(finance_env, "expense.allocate", allocation)
    assert result["allocations"][str(order.id)] == "288.00"
    assert result["allocations"][str(second.id)] == "192.00"
    with pytest.raises(BusinessError):
        command(finance_env, "expense.allocate", allocation)
    with pytest.raises(BusinessError):
        command(finance_env, "expense.confirm", {"expense_id": expense["id"], "amount": "600"})


def test_payroll_overallocation_and_estimates(finance_env: tuple) -> None:
    """工资来源守恒；家属估算不造真实应付、现金或经营费用。"""
    _, store, order = finance_env
    worker = command(
        finance_env,
        "worker.create",
        {"name": "虚构家属", "pay_type": "family_estimate", "piece_policy": "unknown"},
    )
    pool = command(
        finance_env,
        "payroll.create",
        {
            "worker_id": worker["id"],
            "source_key": "estimate-1",
            "month": "2026-10-01",
            "amount": "100",
            "kind": "estimate",
        },
    )
    with pytest.raises(BusinessError):
        command(
            finance_env,
            "payroll.allocate",
            {
                "payroll_id": pool["id"],
                "allocations": [
                    {"order_id": str(order.id), "amount": "101", "service_date": str(DAY)}
                ],
            },
        )
    command(
        finance_env,
        "payroll.allocate",
        {
            "payroll_id": pool["id"],
            "allocations": [{"order_id": str(order.id), "amount": "100", "service_date": str(DAY)}],
        },
    )
    result = order_summary(store, order.id)
    assert Decimal(result["payroll_allocated"]) == 0
    assert Decimal(result["estimated_labor"]) == 100
    assert Decimal(period_report(store, DAY, DAY)["payroll"]) == 0
    with pytest.raises(BusinessError):
        command(
            finance_env,
            "payroll.pay",
            {
                "payroll_id": pool["id"],
                "account_id": account(finance_env, "500"),
                "amount": "100",
                "evidence": "不应支付",
            },
        )


def test_period_events_exclude_prior_month_sales(finance_env: tuple) -> None:
    """跨月订单只能取期间事件，不能把订单累计销售搬进当前月。"""
    _, store, order = finance_env
    SalesEvent.objects.create(
        store=store,
        order=order,
        kind="delivery",
        business_date=date(2026, 9, 30),
        revenue="1000",
        cost="600",
        command_id=uuid4(),
    )
    SalesEvent.objects.create(
        store=store,
        order=order,
        kind="credit",
        business_date=DAY,
        revenue="-100",
        cost="-60",
        command_id=uuid4(),
    )
    period = period_report(store, DAY, DAY)
    assert Decimal(period["revenue"]) == -100
    assert Decimal(period["cost"]) == -60
    assert Decimal(order_summary(store, order.id)["revenue"]) == 900


def test_finance_permissions_precision_and_driver_ownership(finance_env: tuple) -> None:
    """金额超精度拒绝，司机只可报本人任务且不能付款。"""
    _, store, order = finance_env
    aid = account(finance_env, "100")
    with pytest.raises(BusinessError):
        command(
            finance_env,
            "payment.receive",
            {
                "order_id": str(order.id),
                "account_id": aid,
                "amount": "0.001",
                "evidence": "非法分值",
            },
        )
    driver = get_user_model().objects.create_user(username="virtual-driver")
    other_driver = get_user_model().objects.create_user(username="virtual-driver-other")
    Membership.objects.create(store=store, user=driver, role="driver")
    Membership.objects.create(store=store, user=other_driver, role="driver")
    worker = command(
        finance_env,
        "worker.create",
        {
            "name": "虚构司机",
            "pay_type": "monthly",
            "piece_policy": "included",
            "user_id": driver.id,
        },
    )
    trip = command(
        finance_env,
        "trip.create",
        {"driver_id": worker["id"], "reference": "T-1", "order_ids": [str(order.id)]},
    )
    from apps.workforce.models import WorkOrder

    work = WorkOrder.objects.get(trip_id=trip["id"])
    payload = {
        "work_order_id": str(work.id),
        "actual_quantity": "2",
        "actual_unit": "小时",
        "evidence": "虚构作业记录",
    }
    with pytest.raises(BusinessError):
        command((other_driver, store, order), "work.report", payload)
    assert command((driver, store, order), "work.report", payload)["status"] == "reported"
    with pytest.raises(BusinessError):
        command(
            (driver, store, order),
            "payment.transfer",
            {"from_account_id": aid, "to_account_id": aid, "amount": "1", "evidence": "越权"},
        )


def test_s01_known_order_attribution_not_store_profit(finance_env: tuple) -> None:
    """S01订单已知归属488得到1546，额外虚构工资总额不冒充规范完整账。"""
    user, store, order = finance_env
    second = SalesOrder.objects.create(
        store=store,
        customer=order.customer,
        number="S01-B",
        total_amount="2000",
        created_by=user,
        business_date=DAY,
    )
    SalesEvent.objects.create(
        store=store,
        order=order,
        kind="s01_final",
        business_date=DAY,
        revenue="3744",
        cost="1596",
        loss="114",
        command_id=uuid4(),
    )
    transport = command(
        finance_env,
        "expense.create",
        {
            "source_key": "S01-first",
            "category": "transport",
            "amount": "480",
            "status": "confirmed",
        },
    )
    command(
        finance_env,
        "expense.allocate",
        {
            "expense_id": transport["id"],
            "method": "weight",
            "allocations": [
                {"order_id": str(order.id), "basis": "1200"},
                {"order_id": str(second.id), "basis": "800"},
            ],
        },
    )
    extra = command(
        finance_env,
        "expense.create",
        {"source_key": "S01-extra", "category": "transport", "amount": "60", "status": "confirmed"},
    )
    command(
        finance_env,
        "expense.allocate",
        {"expense_id": extra["id"], "allocations": [{"order_id": str(order.id), "basis": "1"}]},
    )
    worker = command(
        finance_env,
        "worker.create",
        {"name": "额外模拟工资来源人员", "pay_type": "monthly", "piece_policy": "included"},
    )
    pool = command(
        finance_env,
        "payroll.create",
        {
            "worker_id": worker["id"],
            "source_key": "extra-fixture-not-s01-known-total",
            "month": "2026-10-01",
            "amount": "6800",
            "kind": "fixed",
        },
    )
    command(
        finance_env,
        "payroll.allocate",
        {
            "payroll_id": pool["id"],
            "allocations": [
                {"order_id": str(order.id), "amount": "140", "service_date": str(DAY)},
                {"order_id": str(second.id), "amount": "80", "service_date": str(DAY)},
            ],
        },
    )
    result = order_summary(store, order.id)
    assert Decimal(result["expense_allocated"]) + Decimal(result["payroll_allocated"]) == Decimal(
        "488"
    )
    assert result["contribution"] == "1546.00"
    assert period_report(store, DAY, DAY)["operating_profit"] is None


def test_closed_month_uses_snapshot_after_next_month_confirmation(
    finance_env: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """10月待确认费于11月确认后，封存10月金额、完整性和警告保持原快照。"""
    from apps.core.models import AccountingPeriod

    user, store, _ = finance_env
    store.settings = {
        "payroll_complete_months": ["2026-10"],
        "expenses_complete_months": ["2026-10"],
    }
    store.save()
    source = command(
        finance_env,
        "expense.create",
        {"source_key": "late-confirmation", "category": "transport", "status": "pending"},
    )
    monkeypatch.setattr(
        "apps.core.commands.timezone.localdate", lambda *args, **kwargs: date(2026, 11, 1)
    )
    execute_command(
        user,
        store.id,
        "period.close",
        uuid4(),
        date(2026, 10, 31),
        {"reason": "虚构月结，未确认费用已明确披露"},
    )
    period = AccountingPeriod.objects.get(store=store, month=date(2026, 10, 1))
    sealed = period.snapshot
    assert sealed["start"] == "2026-10-01"
    assert sealed["end"] == "2026-10-31"
    assert sealed["locked"] is True
    assert sealed["complete"] is False
    assert sealed["operating_profit"] is None
    execute_command(
        user,
        store.id,
        "expense.confirm",
        uuid4(),
        date(2026, 11, 1),
        {"expense_id": source["id"], "amount": "80"},
    )
    expense = ExpenseSource.objects.get(pk=source["id"])
    assert expense.source_date == DAY
    assert expense.business_date == date(2026, 11, 1)
    assert period_report(store, date(2026, 10, 1), date(2026, 10, 31)) == sealed
    assert any("待确认" in warning for warning in sealed["warnings"])
    assert period_report(store, date(2026, 11, 1), date(2026, 11, 30))["expenses"] == "80.00"
    # 返回值修改不能通过共享字典污染再次读取的数据库快照。
    copy = period_report(store, date(2026, 10, 1), date(2026, 10, 31))
    copy["warnings"].clear()
    assert period_report(store, date(2026, 10, 1), date(2026, 10, 31)) == sealed


def test_closed_partial_or_cross_month_report_is_rejected(
    finance_env: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不得将封存整月数字冒充闭期半月或跨月查询结果。"""
    user, store, _ = finance_env
    monkeypatch.setattr(
        "apps.core.commands.timezone.localdate", lambda *args, **kwargs: date(2026, 11, 1)
    )
    execute_command(
        user, store.id, "period.close", uuid4(), date(2026, 10, 31), {"reason": "虚构整月封存"}
    )
    for start, end in [
        (date(2026, 10, 1), date(2026, 10, 15)),
        (date(2026, 10, 15), date(2026, 10, 31)),
        (date(2026, 9, 1), date(2026, 10, 31)),
        (date(2026, 10, 1), date(2026, 11, 30)),
    ]:
        with pytest.raises(BusinessError) as error:
            period_report(store, start, end)
        assert error.value.code == "closed_report_range"
        assert error.value.status == 422
    assert period_report(store, date(2026, 11, 1), date(2026, 11, 15))["locked"] is False
