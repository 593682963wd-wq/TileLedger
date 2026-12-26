"""批次FIFO、越量及历史成交回归。"""

from decimal import Decimal as D

import pytest
from django.db.models import Sum

from apps.core.contracts import BusinessError
from apps.inventory.models import CostLayer, Reservation, StockPosition
from apps.sales.models import SalesEvent, SalesOrderLine
from tests.integration.test_s01_inventory import prepare
from tests.integration.test_s01_inventory import trade as trade

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def test_over_reserve_rolls_back_all_effects(trade) -> None:
    """超合同/现货保留拒绝，不留下占用。"""
    data = prepare(trade)
    with pytest.raises(BusinessError):
        data["run"](
            "inventory.reserve",
            line_id=data["order"]["line_id"],
            warehouse_id=data["warehouse"]["id"],
            batch_id=data["receipt"]["batch_id"],
            quantity="61",
        )
    assert not Reservation.objects.filter(store=data["store"]).exists()
    assert StockPosition.objects.get(store=data["store"]).reserved_quantity == 0


def test_packaging_new_version_does_not_reprice_history(trade) -> None:
    """旧单箱规和金额不受后来包装调整影响。"""
    data = prepare(trade)
    data["run"](
        "packaging.create",
        product_id=data["product"]["id"],
        pieces_per_box="3",
        area_basis="declared",
        area_per_piece="0.63",
    )
    line = SalesOrderLine.objects.get(pk=data["order"]["line_id"])
    assert line.packaging_snapshot["pieces_per_box"] == 4
    assert line.net_amount == D(3840)


def test_same_batch_two_receipts_stay_two_cost_layers(trade) -> None:
    """物理批次相同仍分别保留两次成本。"""
    data = prepare(trade)
    run = data["run"]
    from apps.purchasing.models import PurchaseOrder

    old = PurchaseOrder.objects.get(pk=data["purchase"]["id"])
    purchase = run(
        "purchase.create",
        supplier_id=str(old.supplier_id),
        product_id=data["product"]["id"],
        quantity="50",
        goods_amount="2000",
    )
    receipt = run(
        "purchase.receive",
        purchase_id=purchase["id"],
        warehouse_id=data["warehouse"]["id"],
        quantity="50",
        batch_code="S01",
        color_code="A",
    )
    assert receipt["batch_id"] == data["receipt"]["batch_id"]
    assert CostLayer.objects.filter(store=data["store"]).count() == 2
    run(
        "inventory.reserve",
        line_id=data["order"]["line_id"],
        warehouse_id=data["warehouse"]["id"],
        batch_id=receipt["batch_id"],
        quantity="60",
    )
    delivery = run(
        "order.dispatch",
        order_id=data["order"]["id"],
        line_id=data["order"]["line_id"],
        quantity="60",
    )
    run("delivery.confirm", delivery_id=delivery["id"], quantity="60", evidence="虚构签收")
    assert SalesEvent.objects.filter(store=data["store"]).aggregate(c=Sum("cost"))["c"] == D(1650)


def test_unknown_cost_is_not_zero_profit(trade) -> None:
    """未知采购价格保留空金额且拒绝假利润出库。"""
    run, store = trade
    product = run(
        "product.create", name="模拟辅材", sku="UNKNOWN", base_unit="公斤", quantity_step="0.001"
    )
    supplier = run("supplier.create", name="模拟供应商")
    warehouse = run("warehouse.create", name="模拟仓")
    purchase = run(
        "purchase.create", supplier_id=supplier["id"], product_id=product["id"], quantity="2"
    )
    receipt = run(
        "purchase.receive",
        purchase_id=purchase["id"],
        warehouse_id=warehouse["id"],
        quantity="2",
        batch_code="U",
        color_code="无",
    )
    assert StockPosition.objects.get(store=store).value is None
    customer = run("customer.create", name="模拟客户")
    order = run(
        "order.create",
        customer_id=customer["id"],
        product_id=product["id"],
        quantity="0.125",
        unit_price="30",
    )
    run(
        "inventory.reserve",
        line_id=order["line_id"],
        warehouse_id=warehouse["id"],
        batch_id=receipt["batch_id"],
        quantity="0.125",
    )
    with pytest.raises(BusinessError, match="成本待确认"):
        run("order.dispatch", order_id=order["id"], line_id=order["line_id"], quantity="0.125")
    assert not StockPosition.objects.filter(store=store, state="in_transit").exists()


def test_transfer_partial_receipt_and_double_receipt_rejected(trade) -> None:
    """调拨十片，八片可售、两片待检，原成本层和总量不变。"""
    data = prepare(trade)
    run = data["run"]
    destination = run("warehouse.create", name="模拟分仓")
    transfer = run(
        "inventory.transfer",
        position_id=data["receipt"]["position_id"],
        destination_id=destination["id"],
        quantity="10",
    )
    run("inventory.receive-transfer", transfer_id=transfer["id"], quantity="8", result="saleable")
    run("inventory.receive-transfer", transfer_id=transfer["id"], quantity="2", result="inspection")
    with pytest.raises(BusinessError):
        run(
            "inventory.receive-transfer",
            transfer_id=transfer["id"],
            quantity="10",
            result="saleable",
        )
    assert not SalesEvent.objects.filter(store=data["store"]).exists()
    assert StockPosition.objects.filter(store=data["store"]).aggregate(
        q=Sum("quantity"), v=Sum("value")
    ) == {"q": D(400), "v": D(11000)}
    assert StockPosition.objects.filter(warehouse_id=destination["id"], state="saleable").aggregate(
        q=Sum("quantity")
    )["q"] == D(8)


def test_repeated_tiny_partial_receipts_and_returns_conserve_cents(trade) -> None:
    """六次一片签收和退价不能因逐次四舍五入超出九分钱。"""
    data = prepare(trade)
    run = data["run"]
    from apps.sales.models import SalesOrder

    customer_id = str(SalesOrder.objects.get(pk=data["order"]["id"]).customer_id)
    order = run(
        "order.create",
        customer_id=customer_id,
        product_id=data["product"]["id"],
        quantity="6",
        unit_price="0.015",
    )
    run(
        "inventory.reserve",
        line_id=order["line_id"],
        warehouse_id=data["warehouse"]["id"],
        batch_id=data["receipt"]["batch_id"],
        quantity="6",
    )
    delivery = run("order.dispatch", order_id=order["id"], line_id=order["line_id"], quantity="6")
    for _ in range(6):
        run("delivery.confirm", delivery_id=delivery["id"], quantity="1", evidence="虚构逐片签收")
    assert SalesEvent.objects.filter(order_id=order["id"]).aggregate(r=Sum("revenue"))["r"] == D(
        "0.09"
    )
    assert not SalesEvent.objects.filter(
        order_id=order["id"], kind="delivery_confirm", revenue__lt=0
    ).exists()
    for _ in range(6):
        returned = run(
            "return.receive", delivery_id=delivery["id"], quantity="1", reason="虚构逐片退回"
        )
        run("return.inspect", return_id=returned["id"], result="saleable")
        run("return.credit", return_id=returned["id"])
    assert SalesEvent.objects.filter(order_id=order["id"]).aggregate(r=Sum("revenue"))["r"] == D(0)
    assert not SalesEvent.objects.filter(
        order_id=order["id"], kind="return_credit", revenue__gt=0
    ).exists()


def test_sales_and_stock_events_are_append_only(trade) -> None:
    """普通ORM修改和删除已过账流水拒绝。"""
    data = prepare(trade)
    from apps.inventory.models import StockMovement

    movement = StockMovement.objects.get(store=data["store"])
    with pytest.raises((ValueError, BusinessError)):
        StockMovement.objects.filter(pk=movement.pk).update(quantity=D(999))
    with pytest.raises((ValueError, BusinessError)):
        movement.delete()
