"""真实命令回放S01库存销售及迟到费用。"""

from datetime import date
from decimal import Decimal as D
from uuid import uuid4

import pytest
from django.contrib.auth import get_user_model
from django.db.models import Sum

from apps.core.commands import execute_command
from apps.core.models import Membership, Store
from apps.inventory.models import CostLayer, StockPosition
from apps.sales.models import SalesEvent

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.fixture
def trade():
    """每例使用隔离门店与虚构操作员，统一真实命令入口。"""
    user = get_user_model().objects.create_user(username="virtual-inventory-owner")
    store = Store.objects.create(name="虚拟S01库存门店", is_demo=True)
    Membership.objects.create(store=store, user=user, role="owner")

    def run(action: str, **payload) -> dict:
        return execute_command(user, store.id, action, uuid4(), date(2026, 10, 5), payload)[
            "result"
        ]

    return run, store


def prepare(trade) -> dict:
    """建立400片11000元独立收货层与60片合同。"""
    run, store = trade
    product = run("product.create", name="模拟800瓷砖", sku="DEMO800")
    run(
        "packaging.create",
        product_id=product["id"],
        pieces_per_box="4",
        area_basis="dimensions",
        length_mm="800",
        width_mm="800",
    )
    warehouse = run("warehouse.create", name="虚拟主仓A位")
    supplier = run("supplier.create", name="虚构供应商")
    purchase = run(
        "purchase.create",
        supplier_id=supplier["id"],
        product_id=product["id"],
        quantity="400",
        goods_amount="10000",
    )
    receipt = run(
        "purchase.receive",
        purchase_id=purchase["id"],
        warehouse_id=warehouse["id"],
        quantity="400",
        batch_code="S01",
        color_code="A",
        freight_estimate="800",
        unloading_amount="200",
    )
    customer = run("customer.create", name="虚构客户")
    order = run(
        "order.create",
        customer_id=customer["id"],
        product_id=product["id"],
        quantity="60",
        unit_price="100",
        pricing_unit="sqm",
        service_amount="160",
    )
    return {
        "run": run,
        "store": store,
        "product": product,
        "warehouse": warehouse,
        "purchase": purchase,
        "receipt": receipt,
        "order": order,
    }


def test_s01_inventory_revenue_and_late_cost(trade) -> None:
    """先退回再补差，最终340片9690，净收入3744/成本1596/损失114。"""
    data = prepare(trade)
    run, order, receipt = data["run"], data["order"], data["receipt"]
    reserve_args = {
        "line_id": order["line_id"],
        "warehouse_id": data["warehouse"]["id"],
        "batch_id": receipt["batch_id"],
    }
    run("inventory.reserve", **reserve_args, quantity="60")
    delivery = run("order.dispatch", order_id=order["id"], line_id=order["line_id"], quantity="60")
    assert not SalesEvent.objects.filter(store=data["store"]).exists()
    assert StockPosition.objects.filter(store=data["store"], state="in_transit").aggregate(
        q=Sum("quantity")
    )["q"] == D(60)
    run("delivery.confirm", delivery_id=delivery["id"], quantity="56", evidence="虚构客户现场核验")
    assert SalesEvent.objects.filter(store=data["store"]).aggregate(r=Sum("revenue"))["r"] == D(
        3584
    )
    run("delivery.damage", delivery_id=delivery["id"], quantity="4", reason="虚构店主确认签前损失")
    run("inventory.reserve", **reserve_args, quantity="4")
    second = run("order.dispatch", order_id=order["id"], line_id=order["line_id"], quantity="4")
    run("delivery.confirm", delivery_id=second["id"], quantity="4", evidence="补足原合同，虚构签收")
    returned = run(
        "return.receive", delivery_id=delivery["id"], quantity="4", reason="模拟余砖退回"
    )
    run("return.inspect", return_id=returned["id"], result="saleable")
    run("return.credit", return_id=returned["id"])
    run("purchase.adjust-cost", receipt_id=receipt["id"], actual_freight="1200")
    totals = SalesEvent.objects.filter(store=data["store"]).aggregate(
        revenue=Sum("revenue"), cost=Sum("cost"), loss=Sum("loss"), quantity=Sum("quantity")
    )
    assert totals == {"revenue": D(3744), "cost": D(1596), "loss": D(114), "quantity": D(56)}
    balance = StockPosition.objects.filter(store=data["store"], state="saleable").aggregate(
        q=Sum("quantity"), v=Sum("value")
    )
    assert balance == {"q": D(340), "v": D(9690)}
    assert StockPosition.objects.filter(store=data["store"], state="in_transit").aggregate(
        q=Sum("quantity")
    )["q"] == D(0)
    assert CostLayer.objects.get(store=data["store"]).total_cost == D(11400)
    assert sum(
        StockPosition.objects.filter(store=data["store"]).values_list("value", flat=True)
    ) == D(11400)
