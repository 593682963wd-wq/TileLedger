"""直接命令验证同店销售对象隔离。"""

from datetime import date
from uuid import uuid4

import pytest
from django.contrib.auth import get_user_model

from apps.core.commands import execute_command
from apps.core.contracts import BusinessError
from apps.core.models import AuditEvent, CommandReceipt, Membership
from apps.inventory.models import Reservation
from apps.sales.models import Customer, SalesOrder
from tests.integration.test_s01_inventory import prepare
from tests.integration.test_s01_inventory import trade as trade

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def salesperson(store, username: str):
    """建立同店独立销售，真实命令入口无需浏览器选择器。"""
    user = get_user_model().objects.create_user(username=username)
    Membership.objects.create(store=store, user=user, role="sales")

    def run(action: str, **payload) -> dict:
        return execute_command(user, store.id, action, uuid4(), date(2026, 10, 5), payload)[
            "result"
        ]

    return user, run


def test_sales_cannot_cancel_reserve_or_order_other_customer(trade) -> None:
    """猜到同店UUID也不能取消、配货或借开单读取别人的客户。"""
    data = prepare(trade)
    _, run = salesperson(data["store"], "simulated-sales-a")
    _, other_run = salesperson(data["store"], "simulated-other-sales")
    other_customer = other_run("customer.create", name="虚构另一销售客户", phone="虚构私有号码")
    other_order = other_run(
        "order.create",
        customer_id=other_customer["id"],
        product_id=data["product"]["id"],
        quantity="2",
        unit_price="10",
    )
    other = SalesOrder.objects.get(pk=other_order["id"])
    initial_orders = SalesOrder.objects.count()
    initial_receipts = CommandReceipt.objects.count()
    initial_audits = AuditEvent.objects.count()
    commands = [
        ("order.cancel", {"order_id": str(other.id)}),
        (
            "inventory.reserve",
            {
                "line_id": other_order["line_id"],
                "warehouse_id": data["warehouse"]["id"],
                "batch_id": data["receipt"]["batch_id"],
                "quantity": "1",
            },
        ),
        (
            "order.create",
            {
                "customer_id": str(other.customer_id),
                "product_id": data["product"]["id"],
                "quantity": "1",
                "unit_price": "1",
            },
        ),
    ]
    for action, payload in commands:
        with pytest.raises(BusinessError) as error:
            run(action, **payload)
        assert error.value.status == 404
    other.refresh_from_db()
    assert other.status == "confirmed"
    assert not Reservation.objects.exists()
    assert SalesOrder.objects.count() == initial_orders
    assert CommandReceipt.objects.count() == initial_receipts
    assert AuditEvent.objects.count() == initial_audits


def test_sales_own_customer_survives_new_context_and_own_order_works(trade) -> None:
    """新客归属持久化；全新命令上下文仍能开单、保留和取消。"""
    data = prepare(trade)
    user, run = salesperson(data["store"], "simulated-sales-b")
    customer = run("customer.create", name="虚构本人客户", phone="虚构号码")
    assert Customer.objects.get(pk=customer["id"]).created_by_id == user.id
    order = run(
        "order.create",
        customer_id=customer["id"],
        product_id=data["product"]["id"],
        quantity="2",
        unit_price="10",
    )
    run(
        "inventory.reserve",
        line_id=order["line_id"],
        warehouse_id=data["warehouse"]["id"],
        batch_id=data["receipt"]["batch_id"],
        quantity="2",
    )
    run("order.cancel", order_id=order["id"])
    assert SalesOrder.objects.get(pk=order["id"]).status == "cancelled"
    assert not Reservation.objects.filter(quantity__gt=0).exists()


def test_sales_cannot_inject_customer_owner_or_order_owner(trade) -> None:
    """额外归属字段必须拒绝而不是忽略，不能覆盖服务端赋值。"""
    data = prepare(trade)
    _, run = salesperson(data["store"], "simulated-sales-c")
    with pytest.raises(BusinessError) as error:
        run("customer.create", name="虚构客户", created_by="someone-else")
    assert error.value.status == 422


def test_owner_and_warehouse_keep_authorized_cross_sales_operations(trade) -> None:
    """仓管可接收已审批采购且无需知道金额，也能为销售订单配货。"""
    data = prepare(trade)
    warehouse_user = get_user_model().objects.create_user(username="simulated-warehouse")
    Membership.objects.create(store=data["store"], user=warehouse_user, role="warehouse")
    result = execute_command(
        warehouse_user,
        data["store"].id,
        "inventory.reserve",
        uuid4(),
        date(2026, 10, 5),
        {
            "line_id": data["order"]["line_id"],
            "warehouse_id": data["warehouse"]["id"],
            "batch_id": data["receipt"]["batch_id"],
            "quantity": "1",
        },
    )
    assert result["status"] == "committed"
    assert Reservation.objects.filter(quantity=1).exists()
    from apps.purchasing.models import PurchaseOrder, Receipt

    old = PurchaseOrder.objects.get(pk=data["purchase"]["id"])
    purchase = data["run"](
        "purchase.create",
        supplier_id=str(old.supplier_id),
        product_id=data["product"]["id"],
        quantity="10",
        goods_amount="250",
    )
    received = execute_command(
        warehouse_user,
        data["store"].id,
        "purchase.receive",
        uuid4(),
        date(2026, 10, 5),
        {
            "purchase_id": purchase["id"],
            "warehouse_id": data["warehouse"]["id"],
            "quantity": "10",
            "batch_code": "WAREHOUSE",
            "color_code": "B",
        },
    )
    assert received["status"] == "committed"
    assert Receipt.objects.get(pk=received["result"]["id"]).goods_amount == 250
    assert "goods_amount" not in received["result"]
    assert "value" not in received["result"]


def test_nested_order_fields_cannot_inject_cost_or_owner(trade) -> None:
    """多行订单中的额外成本/归属字段同样拒绝且整单无副作用。"""
    data = prepare(trade)
    _, run = salesperson(data["store"], "simulated-sales-d")
    customer = run("customer.create", name="模拟本人客户")
    before = SalesOrder.objects.count()
    with pytest.raises(BusinessError) as error:
        run(
            "order.create",
            customer_id=customer["id"],
            lines=[
                {
                    "product_id": data["product"]["id"],
                    "quantity": "1",
                    "unit_price": "10",
                    "cost": "0",
                }
            ],
        )
    assert error.value.code == "unknown_fields"
    assert SalesOrder.objects.count() == before
