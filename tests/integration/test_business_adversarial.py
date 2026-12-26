"""对抗日期、资金与多人营业闭环回归。"""

from datetime import date
from decimal import Decimal as D
from uuid import uuid4

import pytest
from django.contrib.auth import get_user_model
from django.db.models import Sum

from apps.core.commands import execute_command
from apps.core.contracts import BusinessError
from apps.core.models import AuditEvent, Membership, Store
from apps.finance.models import CashAccount, ExpenseSource, MoneyEvent
from apps.inventory.models import StockPosition
from apps.sales.models import SalesEvent

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.fixture
def shop():
    """虚构门店多角色共用真实命令入口，日期可显式补录。"""
    store = Store.objects.create(name="对抗验证虚构店", is_demo=True)
    users = {}
    for role in ("owner", "finance", "sales", "warehouse", "driver"):
        user = get_user_model().objects.create_user(username=f"adversarial-{role}")
        Membership.objects.create(store=store, user=user, role=role)
        users[role] = user

    def run(action: str, *, day: int = 5, role: str = "owner", command_id=None, **payload):
        return execute_command(
            users[role], store.id, action, command_id or uuid4(), date(2026, 10, day), payload
        )["result"]

    product = run("product.create", name="模拟砖", sku="ADV-01")
    warehouse = run("warehouse.create", name="虚构主仓")
    supplier = run("supplier.create", name="虚构厂家")
    purchase = run(
        "purchase.create",
        supplier_id=supplier["id"],
        product_id=product["id"],
        quantity="100",
        goods_amount="500",
    )
    receipt = run(
        "purchase.receive",
        purchase_id=purchase["id"],
        warehouse_id=warehouse["id"],
        quantity="100",
        batch_code="B01",
        color_code="C01",
    )
    customer = run("customer.create", role="sales", name="虚构消费者")
    order = run(
        "order.create",
        role="sales",
        customer_id=customer["id"],
        product_id=product["id"],
        quantity="10",
        unit_price="10",
    )
    return {
        "run": run,
        "store": store,
        "users": users,
        "product": product,
        "warehouse": warehouse,
        "supplier": supplier,
        "purchase": purchase,
        "receipt": receipt,
        "customer": customer,
        "order": order,
    }


def account(shop, amount="0"):
    return shop["run"]("cash-account.create", name="虚构经营账户", opening_balance=amount)["id"]


def deliver(shop, day=6):
    """仓管按单配货交付，返回真实配送ID。"""
    run, order = shop["run"], shop["order"]
    run(
        "inventory.reserve",
        role="warehouse",
        day=day,
        line_id=order["line_id"],
        warehouse_id=shop["warehouse"]["id"],
        batch_id=shop["receipt"]["batch_id"],
        quantity="10",
    )
    delivery = run(
        "order.dispatch",
        role="warehouse",
        day=day,
        order_id=order["id"],
        line_id=order["line_id"],
        quantity="10",
    )
    run(
        "delivery.confirm",
        role="warehouse",
        day=day,
        delivery_id=delivery["id"],
        quantity="10",
        evidence="模拟消费者签收10片",
    )
    return delivery


def assert_rejected_without_events(shop, action, **payload):
    """拒绝必须原子回滚，资金和审计不能留下半笔过账。"""
    before = (
        MoneyEvent.objects.count(),
        AuditEvent.objects.count(),
        list(CashAccount.objects.order_by("id").values_list("id", "balance")),
    )
    with pytest.raises(BusinessError):
        shop["run"](action, **payload)
    assert (
        MoneyEvent.objects.count(),
        AuditEvent.objects.count(),
        list(CashAccount.objects.order_by("id").values_list("id", "balance")),
    ) == before


def test_cash_cannot_spend_future_receipts(shop):
    """10日到账不可支撑8日付款，即使当前余额足够。"""
    run = shop["run"]
    aid, bid = account(shop), account(shop)
    run(
        "payment.receive",
        day=10,
        order_id=shop["order"]["id"],
        account_id=aid,
        amount="100",
        evidence="10日模拟到账",
    )
    assert_rejected_without_events(
        shop,
        "payment.transfer",
        day=8,
        from_account_id=aid,
        to_account_id=bid,
        amount="80",
        evidence="倒填付款",
    )


def test_backdated_debit_cannot_break_later_recorded_balance(shop):
    """补9日支出不能令已登记10日余额负数，11日补款不能掩盖。"""
    run = shop["run"]
    aid, bid = account(shop, "100"), account(shop)
    run(
        "payment.transfer",
        day=10,
        from_account_id=aid,
        to_account_id=bid,
        amount="100",
        evidence="10日模拟转出",
    )
    run(
        "payment.receive",
        day=11,
        order_id=shop["order"]["id"],
        account_id=aid,
        amount="100",
        evidence="11日模拟到账",
    )
    assert_rejected_without_events(
        shop,
        "payment.transfer",
        day=9,
        from_account_id=aid,
        to_account_id=bid,
        amount="80",
        evidence="9日补录",
    )


def test_valid_backdated_cash_entry_remains_allowed(shop):
    """真正有期初余额支撑的补录仍可成功，不强制顺序录入。"""
    run = shop["run"]
    aid, bid = account(shop, "200"), account(shop)
    run(
        "payment.transfer",
        day=10,
        from_account_id=aid,
        to_account_id=bid,
        amount="100",
        evidence="10日支出",
    )
    run(
        "payment.transfer",
        day=8,
        from_account_id=aid,
        to_account_id=bid,
        amount="50",
        evidence="8日合法补录",
    )
    assert CashAccount.objects.get(pk=aid).balance == D("50")
    assert CashAccount.objects.get(pk=bid).balance == D("150")


def test_refund_cannot_borrow_future_return_credit(shop):
    """9日才批准退价，8日不能回填已获准退款。"""
    run = shop["run"]
    aid = account(shop, "100")
    run(
        "payment.receive",
        order_id=shop["order"]["id"],
        account_id=aid,
        amount="100",
        evidence="模拟预付",
    )
    delivery = deliver(shop)
    returned = run(
        "return.receive", day=9, delivery_id=delivery["id"], quantity="2", reason="模拟余砖"
    )
    run("return.inspect", day=9, return_id=returned["id"], result="saleable")
    run("return.credit", day=9, return_id=returned["id"])
    assert_rejected_without_events(
        shop,
        "payment.refund",
        day=8,
        order_id=shop["order"]["id"],
        account_id=aid,
        amount="20",
        reason="提前退款",
        evidence="倒填日期",
    )


@pytest.mark.parametrize("action", ["expense.confirm", "expense.allocate", "expense.pay"])
def test_expense_actions_cannot_precede_source(shop, action):
    """未存在或尚未确认的费用，不能在较早业务日确认、分配、付款。"""
    run = shop["run"]
    aid = account(shop, "100")
    source = run(
        "expense.create", day=9, source_key="expense-later", category="transport", status="pending"
    )
    if action != "expense.confirm":
        run("expense.confirm", day=10, expense_id=source["id"], amount="50")
    payload = {"expense_id": source["id"], "day": 8}
    if action == "expense.confirm":
        payload["amount"] = "50"
    elif action == "expense.allocate":
        payload["allocations"] = [{"order_id": shop["order"]["id"], "basis": "1"}]
    else:
        payload.update(account_id=aid, amount="50", evidence="模拟费用付款")
    assert_rejected_without_events(shop, action, **payload)
    assert ExpenseSource.objects.get(pk=source["id"]).paid_amount == 0


@pytest.mark.parametrize("action", ["payroll.allocate", "payroll.pay"])
def test_payroll_actions_cannot_precede_pool(shop, action):
    """工资来源10日才确认，不可8日先付款或分配尚不存在的来源。"""
    run = shop["run"]
    aid = account(shop, "100")
    worker = run("worker.create", name="模拟工人", pay_type="monthly", piece_policy="included")
    pool = run(
        "payroll.create",
        day=10,
        worker_id=worker["id"],
        source_key="pool-later",
        month="2026-10-01",
        amount="50",
        kind="fixed",
    )
    payload = {"payroll_id": pool["id"], "day": 8}
    if action == "payroll.pay":
        payload.update(account_id=aid, amount="50", evidence="模拟工资支付")
    else:
        payload["allocations"] = [
            {"order_id": shop["order"]["id"], "amount": "50", "service_date": "2026-10-06"}
        ]
    assert_rejected_without_events(shop, action, **payload)


@pytest.mark.parametrize(
    "action", ["inventory.receive-transfer", "purchase.adjust-cost", "order.dispatch"]
)
def test_inventory_actions_cannot_use_future_source(shop, action):
    """调拨收货、成本调整、发货不可发生在各自源事件之前。"""
    run = shop["run"]
    if action == "inventory.receive-transfer":
        destination = run("warehouse.create", name="模拟分仓")
        transfer = run(
            "inventory.transfer",
            day=10,
            position_id=shop["receipt"]["position_id"],
            destination_id=destination["id"],
            quantity="10",
        )
        payload = {"transfer_id": transfer["id"], "quantity": "10", "day": 8}
    elif action == "purchase.adjust-cost":
        payload = {"receipt_id": shop["receipt"]["id"], "actual_freight": "10", "day": 4}
    else:
        run(
            "inventory.reserve",
            line_id=shop["order"]["line_id"],
            quantity="10",
            warehouse_id=shop["warehouse"]["id"],
            batch_id=shop["receipt"]["batch_id"],
        )
        payload = {
            "order_id": shop["order"]["id"],
            "line_id": shop["order"]["line_id"],
            "quantity": "10",
            "day": 4,
        }
    before = list(StockPosition.objects.order_by("id").values_list("id", "quantity", "value"))
    with pytest.raises(BusinessError):
        run(action, **payload)
    assert (
        list(StockPosition.objects.order_by("id").values_list("id", "quantity", "value")) == before
    )


def test_late_cost_cannot_rewrite_before_already_recorded_sale(shop):
    """按当前去向分配成本时不能把10日已售成本回填到8日未售账期。"""
    deliver(shop, day=10)
    with pytest.raises(BusinessError):
        shop["run"](
            "purchase.adjust-cost", day=8, receipt_id=shop["receipt"]["id"], actual_freight="100"
        )
    assert not SalesEvent.objects.filter(kind="cost_adjustment").exists()


def test_future_cost_not_recognized_in_earlier_sale(shop):
    """10日调整后不能补8日签收并将未来成本写入8日利润。"""
    run, order = shop["run"], shop["order"]
    run(
        "inventory.reserve",
        line_id=order["line_id"],
        warehouse_id=shop["warehouse"]["id"],
        batch_id=shop["receipt"]["batch_id"],
        quantity="10",
    )
    delivery = run(
        "order.dispatch", day=6, order_id=order["id"], line_id=order["line_id"], quantity="10"
    )
    run("purchase.adjust-cost", day=10, receipt_id=shop["receipt"]["id"], actual_freight="100")
    with pytest.raises(BusinessError):
        run(
            "delivery.confirm",
            day=8,
            delivery_id=delivery["id"],
            quantity="10",
            evidence="模拟补录",
        )
    assert not SalesEvent.objects.exists()


@pytest.mark.parametrize(
    "quantity,price", [("1000000000", "1000000000"), ("999999999", "999999999")]
)
def test_order_computed_total_overflow_is_controlled(shop, quantity, price):
    """单字段合法但乘积超过账本可表示金额，必须业务拒绝而非数据库500。"""
    with pytest.raises(BusinessError) as error:
        shop["run"](
            "order.create",
            role="sales",
            customer_id=shop["customer"]["id"],
            product_id=shop["product"]["id"],
            quantity=quantity,
            unit_price=price,
        )
    assert error.value.code == "amount_out_of_range"


def test_known_purchase_price_cannot_be_replaced_at_receipt(shop):
    """合同货价100与收货手填200不能让成本200、供应商应付100。"""
    run = shop["run"]
    purchase = run(
        "purchase.create",
        supplier_id=shop["supplier"]["id"],
        product_id=shop["product"]["id"],
        quantity="10",
        goods_amount="100",
    )
    with pytest.raises(BusinessError):
        run(
            "purchase.receive",
            purchase_id=purchase["id"],
            warehouse_id=shop["warehouse"]["id"],
            quantity="10",
            goods_amount="200",
            batch_code="OTHER",
            color_code="C01",
        )


def test_cancelled_order_has_no_unfulfilled_obligation(shop):
    """取消尚未发货订单后，消费者不再有待履约100元，已付押金可以退回。"""
    from apps.reporting.selectors import order_summary

    run = shop["run"]
    aid = account(shop)
    run(
        "payment.receive",
        order_id=shop["order"]["id"],
        account_id=aid,
        amount="20",
        evidence="模拟押金",
    )
    run("order.cancel", role="sales", order_id=shop["order"]["id"], reason="消费者取消")
    summary = order_summary(shop["store"], shop["order"]["id"])
    assert D(summary["contract_unfulfilled"]) == 0
    assert D(summary["refundable"]) == 20
    run(
        "payment.refund",
        role="finance",
        order_id=shop["order"]["id"],
        account_id=aid,
        amount="20",
        evidence="押金退回",
        reason="订单取消",
    )
    assert CashAccount.objects.get(pk=aid).balance == 0


def test_store_roles_complete_purchase_sale_return_and_cash_conservation(shop):
    """销售、仓管、司机、财务和店主依次闭环，消费者付款退货的账量守恒。"""
    from apps.reporting.selectors import order_summary, period_report
    from apps.workforce.models import WorkOrder

    run, order = shop["run"], shop["order"]
    aid = account(shop, "1000")
    run(
        "supplier.pay",
        role="finance",
        purchase_id=shop["purchase"]["id"],
        account_id=aid,
        amount="500",
        evidence="虚构采购付款",
    )
    command_id = uuid4()
    deposit = dict(order_id=order["id"], account_id=aid, amount="30", evidence="客户模拟预付款")
    first = run("payment.receive", role="sales", command_id=command_id, **deposit)
    assert run("payment.receive", role="sales", command_id=command_id, **deposit) == first
    assert not SalesEvent.objects.exists()
    worker = run(
        "worker.create",
        role="finance",
        name="模拟司机",
        pay_type="monthly",
        piece_policy="included",
        user_id=shop["users"]["driver"].pk,
    )
    trip = run(
        "trip.create",
        role="finance",
        day=6,
        driver_id=worker["id"],
        reference="模拟配送车次",
        order_ids=[order["id"]],
    )
    work = WorkOrder.objects.get(trip_id=trip["id"])
    run(
        "work.report",
        role="driver",
        day=6,
        work_order_id=str(work.id),
        actual_quantity="2",
        actual_unit="小时",
        evidence="模拟卸货作业",
    )
    run(
        "inventory.reserve",
        role="sales",
        day=6,
        line_id=order["line_id"],
        warehouse_id=shop["warehouse"]["id"],
        batch_id=shop["receipt"]["batch_id"],
        quantity="10",
    )
    delivery = run(
        "order.dispatch",
        role="warehouse",
        day=6,
        order_id=order["id"],
        line_id=order["line_id"],
        quantity="10",
    )
    with pytest.raises(BusinessError):
        run(
            "delivery.confirm",
            role="driver",
            day=6,
            delivery_id=delivery["id"],
            quantity="4",
            evidence="司机不能自行批准签收",
        )
    run(
        "delivery.confirm",
        role="warehouse",
        day=6,
        delivery_id=delivery["id"],
        quantity="4",
        evidence="客户先签4片",
    )
    assert D(order_summary(shop["store"], order["id"])["receivable"]) == 10
    run(
        "delivery.confirm",
        role="warehouse",
        day=7,
        delivery_id=delivery["id"],
        quantity="6",
        evidence="客户补签6片",
    )
    run(
        "payment.receive",
        role="finance",
        day=7,
        order_id=order["id"],
        account_id=aid,
        amount="70",
        evidence="消费者付尾款",
    )
    returned = run(
        "return.receive",
        role="warehouse",
        day=8,
        delivery_id=delivery["id"],
        quantity="2",
        reason="消费者退2片余砖",
    )
    run("return.inspect", role="warehouse", day=8, return_id=returned["id"], result="saleable")
    run("return.credit", role="finance", day=8, return_id=returned["id"])
    run(
        "payment.refund",
        role="finance",
        day=8,
        order_id=order["id"],
        account_id=aid,
        amount="20",
        evidence="模拟退款到账",
        reason="余砖退价",
    )
    assert_rejected_without_events(
        shop,
        "payment.refund",
        role="finance",
        day=8,
        order_id=order["id"],
        account_id=aid,
        amount="20",
        evidence="重复退款",
        reason="不得重复",
    )
    expense = run(
        "expense.create",
        role="finance",
        day=8,
        source_key="delivery-10",
        category="transport",
        amount="10",
        status="confirmed",
    )
    run(
        "expense.allocate",
        role="finance",
        day=8,
        expense_id=expense["id"],
        allocations=[{"order_id": order["id"], "basis": "1"}],
    )
    run(
        "expense.pay",
        role="finance",
        day=8,
        expense_id=expense["id"],
        account_id=aid,
        amount="10",
        evidence="付实际运费",
    )
    pool = run(
        "payroll.create",
        role="finance",
        day=8,
        worker_id=worker["id"],
        source_key="monthly-pay",
        month="2026-10-01",
        amount="15",
        kind="fixed",
    )
    run(
        "payroll.allocate",
        role="finance",
        day=8,
        payroll_id=pool["id"],
        allocations=[{"order_id": order["id"], "amount": "10", "service_date": "2026-10-06"}],
    )
    run(
        "payroll.pay",
        role="finance",
        day=8,
        payroll_id=pool["id"],
        account_id=aid,
        amount="15",
        evidence="司机已领工资",
    )
    run(
        "period.review",
        day=8,
        payroll_complete=True,
        expenses_complete=True,
        cash_complete=True,
        reason="模拟流水独立核对完毕",
    )
    shop["store"].refresh_from_db()
    report = period_report(shop["store"], date(2026, 10, 1), date(2026, 10, 31))
    summary = order_summary(shop["store"], order["id"])
    assert D(summary["net_receipts"]) == D(summary["revenue"]) == 80
    assert D(summary["cost"]) == 40
    assert D(summary["contribution"]) == 20
    assert report["complete"] is True
    assert D(report["operating_profit"]) == 15
    assert CashAccount.objects.get(pk=aid).balance == 555
    assert MoneyEvent.objects.aggregate(total=Sum("amount"))["total"] == -445
    stock = StockPosition.objects.filter(state="saleable").aggregate(
        quantity=Sum("quantity"), value=Sum("value")
    )
    assert stock == {"quantity": D(92), "value": D(460)}
    assert StockPosition.objects.aggregate(total=Sum("value"))["total"] == 500


@pytest.mark.parametrize("bad", ["-1", "0", "NaN", "Infinity", "0.001", "1000000001"])
def test_malicious_receipt_amount_never_changes_cash(shop, bad):
    aid = account(shop)
    assert_rejected_without_events(
        shop,
        "payment.receive",
        role="sales",
        order_id=shop["order"]["id"],
        account_id=aid,
        amount=bad,
        evidence="模拟非法输入",
    )


def test_split_returns_preserve_discount_cents(shop):
    """三次退货退价合计恰为2.99元，累计原成本和现金完全归零。"""
    run = shop["run"]
    order = run(
        "order.create",
        role="sales",
        customer_id=shop["customer"]["id"],
        product_id=shop["product"]["id"],
        quantity="3",
        unit_price="1",
        discount="0.01",
    )
    aid = account(shop)
    run("payment.receive", order_id=order["id"], account_id=aid, amount="2.99", evidence="三片成交")
    run(
        "inventory.reserve",
        line_id=order["line_id"],
        warehouse_id=shop["warehouse"]["id"],
        batch_id=shop["receipt"]["batch_id"],
        quantity="3",
    )
    delivery = run("order.dispatch", order_id=order["id"], line_id=order["line_id"], quantity="3")
    run("delivery.confirm", delivery_id=delivery["id"], quantity="3", evidence="模拟签收")
    credited = []
    for day in (6, 7, 8):
        returned = run(
            "return.receive", day=day, delivery_id=delivery["id"], quantity="1", reason="逐片退回"
        )
        run("return.inspect", day=day, return_id=returned["id"], result="saleable")
        credit = run("return.credit", day=day, return_id=returned["id"])
        credited.append(D(credit["amount"]))
        run(
            "payment.refund",
            day=day,
            order_id=order["id"],
            account_id=aid,
            amount=credit["amount"],
            reason="逐片退价",
            evidence="模拟到账",
        )
    assert sum(credited) == D("2.99")
    assert CashAccount.objects.get(pk=aid).balance == 0
    assert SalesEvent.objects.filter(order_id=order["id"]).aggregate(
        revenue=Sum("revenue"), cost=Sum("cost")
    ) == {"revenue": D(0), "cost": D(0)}


def concurrent_pair(fn):
    """两条真实PostgreSQL连接同时请求，连接在线程结束时关闭。"""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connections

    barrier = Barrier(2)

    def worker():
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            try:
                fn()
                return "committed"
            except BusinessError as error:
                return error.code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(worker) for _ in range(2)]
        return [future.result(timeout=15) for future in futures]


@pytest.mark.concurrency
@pytest.mark.django_db(transaction=True)
def test_two_cashiers_cannot_refund_same_credit_twice(shop):
    run = shop["run"]
    aid = account(shop)
    run(
        "payment.receive",
        order_id=shop["order"]["id"],
        account_id=aid,
        amount="100",
        evidence="已付全款",
    )
    delivery = deliver(shop)
    returned = run("return.receive", day=7, delivery_id=delivery["id"], quantity="2", reason="退砖")
    run("return.inspect", day=7, return_id=returned["id"], result="saleable")
    run("return.credit", day=7, return_id=returned["id"])
    results = concurrent_pair(
        lambda: run(
            "payment.refund",
            role="finance",
            day=7,
            order_id=shop["order"]["id"],
            account_id=aid,
            amount="20",
            reason="同时退款",
            evidence="模拟付款",
        )
    )
    assert results.count("committed") == 1
    assert MoneyEvent.objects.filter(kind="refund").count() == 1
    assert CashAccount.objects.get(pk=aid).balance == 80


@pytest.mark.concurrency
@pytest.mark.django_db(transaction=True)
def test_simultaneous_returns_cannot_exceed_original_delivery(shop):
    run = shop["run"]
    delivery = deliver(shop)
    results = concurrent_pair(
        lambda: run(
            "return.receive",
            role="warehouse",
            day=7,
            delivery_id=delivery["id"],
            quantity="6",
            reason="同时点收",
        )
    )
    assert results.count("committed") == 1
    assert StockPosition.objects.filter(state="inspection").aggregate(q=Sum("quantity"))["q"] == 6
    assert StockPosition.objects.filter(state="sold").aggregate(q=Sum("quantity"))["q"] == 4
    assert StockPosition.objects.aggregate(q=Sum("quantity"))["q"] == 100


@pytest.mark.concurrency
@pytest.mark.django_db(transaction=True)
def test_simultaneous_transfer_and_receipt_cannot_duplicate_stock(shop):
    run = shop["run"]
    from apps.inventory.models import StockTransfer

    warehouse = run("warehouse.create", name="虚构分仓")
    results = concurrent_pair(
        lambda: run(
            "inventory.transfer",
            role="warehouse",
            day=6,
            position_id=shop["receipt"]["position_id"],
            destination_id=warehouse["id"],
            quantity="60",
        )
    )
    assert results.count("committed") == 1
    transfer = StockTransfer.objects.get(store=shop["store"])
    results = concurrent_pair(
        lambda: run(
            "inventory.receive-transfer",
            role="warehouse",
            day=7,
            transfer_id=str(transfer.id),
            quantity="60",
        )
    )
    assert results.count("committed") == 1
    assert (
        StockPosition.objects.filter(state="saleable", warehouse_id=warehouse["id"]).aggregate(
            q=Sum("quantity")
        )["q"]
        == 60
    )
    assert StockPosition.objects.aggregate(q=Sum("quantity"), v=Sum("value")) == {
        "q": D(100),
        "v": D(500),
    }
    assert not SalesEvent.objects.exists()
    assert not MoneyEvent.objects.exists()


def test_cancelled_order_refund_cannot_precede_cancellation(shop):
    """10日才取消合同，8日不能借用后来取消状态退回预付款。"""
    run = shop["run"]
    aid = account(shop)
    run(
        "payment.receive",
        day=6,
        order_id=shop["order"]["id"],
        account_id=aid,
        amount="100",
        evidence="预付全款",
    )
    run("order.cancel", role="sales", day=10, order_id=shop["order"]["id"], reason="客户取消")
    assert_rejected_without_events(
        shop,
        "payment.refund",
        day=8,
        order_id=shop["order"]["id"],
        account_id=aid,
        amount="100",
        reason="取消退款",
        evidence="倒填日期",
    )


def test_historical_refund_does_not_consume_later_refunds_source(shop):
    """7日退价已被8日退款用掉，9日新增退价不能再支撑补7日退款。"""
    run = shop["run"]
    aid = account(shop, "100")
    run(
        "payment.receive",
        order_id=shop["order"]["id"],
        account_id=aid,
        amount="100",
        evidence="预付全款",
    )
    delivery = deliver(shop)
    for day in (7, 9):
        returned = run(
            "return.receive", day=day, delivery_id=delivery["id"], quantity="1", reason="逐次退砖"
        )
        run("return.inspect", day=day, return_id=returned["id"], result="saleable")
        run("return.credit", day=day, return_id=returned["id"])
        if day == 7:
            run(
                "payment.refund",
                day=8,
                order_id=shop["order"]["id"],
                account_id=aid,
                amount="10",
                reason="第一次退价",
                evidence="模拟已退款",
            )
    assert_rejected_without_events(
        shop,
        "payment.refund",
        day=7,
        order_id=shop["order"]["id"],
        account_id=aid,
        amount="10",
        reason="补录退款",
        evidence="重复占用早期退价",
    )


def test_valid_historical_refund_survives_later_unpaid_delivery(shop):
    """8日原可退20，10日另签5片形成欠款，不应消灭8日真实退款的补录权。"""
    from apps.reporting.selectors import order_summary

    run, order = shop["run"], shop["order"]
    aid = account(shop)
    run(
        "inventory.reserve",
        line_id=order["line_id"],
        warehouse_id=shop["warehouse"]["id"],
        batch_id=shop["receipt"]["batch_id"],
        quantity="10",
    )
    delivery = run(
        "order.dispatch", day=6, order_id=order["id"], line_id=order["line_id"], quantity="10"
    )
    run("delivery.confirm", day=6, delivery_id=delivery["id"], quantity="5", evidence="先签收5片")
    run(
        "payment.receive",
        day=6,
        order_id=order["id"],
        account_id=aid,
        amount="50",
        evidence="付首批款",
    )
    returned = run(
        "return.receive", day=7, delivery_id=delivery["id"], quantity="2", reason="首批退2片"
    )
    run("return.inspect", day=7, return_id=returned["id"], result="saleable")
    run("return.credit", day=7, return_id=returned["id"])
    run(
        "delivery.confirm",
        day=10,
        delivery_id=delivery["id"],
        quantity="5",
        evidence="后批签收未付款",
    )
    run(
        "payment.refund",
        day=8,
        order_id=order["id"],
        account_id=aid,
        amount="20",
        reason="补录当时合法退款",
        evidence="模拟8日退款凭据",
    )
    summary = order_summary(shop["store"], order["id"])
    assert D(summary["receivable"]) == 50
    assert CashAccount.objects.get(pk=aid).balance == 30


@pytest.mark.parametrize("amount", ["5", "6"])
def test_historical_confirmation_checks_only_consumed_fifo_layers(shop, amount):
    """第二层较晚调价只限制消费该层的补录，不阻挡未调价首层的合法签收。"""
    run = shop["run"]
    purchase = run(
        "purchase.create",
        supplier_id=shop["supplier"]["id"],
        product_id=shop["product"]["id"],
        quantity="10",
        goods_amount="100",
    )
    receipts = [
        run(
            "purchase.receive",
            purchase_id=purchase["id"],
            warehouse_id=shop["warehouse"]["id"],
            quantity="5",
            batch_code="FIFO-ONLY",
            color_code="C01",
        )
        for _ in range(2)
    ]
    order = run(
        "order.create",
        customer_id=shop["customer"]["id"],
        product_id=shop["product"]["id"],
        quantity="10",
        unit_price="20",
    )
    run(
        "inventory.reserve",
        line_id=order["line_id"],
        warehouse_id=shop["warehouse"]["id"],
        batch_id=receipts[0]["batch_id"],
        quantity="10",
    )
    delivery = run(
        "order.dispatch",
        day=6,
        order_id=order["id"],
        line_id=order["line_id"],
        quantity="10",
    )
    run("purchase.adjust-cost", day=10, receipt_id=receipts[1]["id"], actual_freight="10")
    positions = StockPosition.objects.filter(delivery_id=delivery["id"])
    before = list(positions.order_by("id").values_list("id", "quantity", "value"))
    audit_count = AuditEvent.objects.count()
    payload = {
        "day": 8,
        "delivery_id": delivery["id"],
        "quantity": amount,
        "evidence": "模拟8日签收凭据",
    }
    if amount == "6":
        with pytest.raises(BusinessError) as error:
            run("delivery.confirm", **payload)
        assert error.value.code == "date_conflict"
        assert list(positions.order_by("id").values_list("id", "quantity", "value")) == before
        assert AuditEvent.objects.count() == audit_count
        assert not SalesEvent.objects.filter(order_id=order["id"]).exists()
    else:
        run("delivery.confirm", **payload)
        assert positions.filter(state="sold").aggregate(q=Sum("quantity"), v=Sum("value")) == {
            "q": D("5"),
            "v": D("50"),
        }
        assert positions.filter(state="in_transit").aggregate(
            q=Sum("quantity"), v=Sum("value")
        ) == {
            "q": D("5"),
            "v": D("60"),
        }
        assert SalesEvent.objects.filter(order_id=order["id"]).aggregate(
            revenue=Sum("revenue"), cost=Sum("cost")
        ) == {
            "revenue": D("100"),
            "cost": D("50"),
        }
    assert positions.aggregate(q=Sum("quantity"), v=Sum("value")) == {"q": D("10"), "v": D("110")}
