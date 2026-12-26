"""验证配送及退货业务日期因果和拒绝回滚。"""

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from apps.core.commands import execute_command
from apps.core.contracts import BusinessError
from apps.core.models import AccountingPeriod, AuditEvent, CommandReceipt, Membership
from apps.delivery.models import Delivery, ReceiptConfirmation, ReturnRecord
from apps.finance.models import CashAccount, MoneyEvent
from apps.inventory.models import StockMovement, StockPosition
from apps.sales.models import SalesEvent, SalesOrder, SalesOrderLine
from tests.integration.test_s01_inventory import prepare
from tests.integration.test_s01_inventory import trade as trade

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.fixture
def shipment(trade: tuple) -> dict:
    """独立虚构账本中建立5日发货60片，并保留实际收款作为回滚对照。"""
    data = prepare(trade)
    run, order = data["run"], data["order"]
    run(
        "inventory.reserve",
        line_id=order["line_id"],
        warehouse_id=data["warehouse"]["id"],
        batch_id=data["receipt"]["batch_id"],
        quantity="60",
    )
    delivery = run("order.dispatch", order_id=order["id"], line_id=order["line_id"], quantity="60")
    account = run("cash-account.create", name="虚构现金", channel="cash")
    run(
        "payment.receive",
        order_id=order["id"],
        account_id=account["id"],
        amount="1000",
        evidence="虚构预付",
    )
    user = Membership.objects.get(store=data["store"], role="owner").user
    return {**data, "delivery": delivery, "user": user}


def on_day(data: dict, day: int, action: str, **payload: object) -> dict:
    """用统一命令入口提交明确业务日期，不直接改业务余额。"""
    return execute_command(
        data["user"], data["store"].id, action, uuid4(), date(2026, 10, day), payload
    )["result"]


def confirm(data: dict, day: int, quantity: str) -> dict:
    """在指定业务日登记该次配送的签收数量。"""
    return on_day(
        data,
        day,
        "delivery.confirm",
        delivery_id=data["delivery"]["id"],
        quantity=quantity,
        evidence="虚构分批签收",
    )


def receive_return(data: dict, day: int, quantity: str) -> dict:
    """在指定业务日点收原配送退回商品。"""
    return on_day(
        data,
        day,
        "return.receive",
        delivery_id=data["delivery"]["id"],
        quantity=quantity,
        reason="虚构余砖退货",
    )


def ledger_state(data: dict) -> dict:
    """对比金额、库存、业务版本和追加流水，证明拒绝没有留下半步修改。"""
    models = (
        AccountingPeriod,
        AuditEvent,
        CommandReceipt,
        Delivery,
        ReceiptConfirmation,
        ReturnRecord,
        CashAccount,
        MoneyEvent,
        StockMovement,
        StockPosition,
        SalesEvent,
        SalesOrder,
        SalesOrderLine,
    )
    return {
        model.__name__: list(model.objects.filter(store=data["store"]).order_by("pk").values())
        for model in models
    }


def assert_date_rejected(data: dict, day: int, action: str, **payload: object) -> None:
    """日期错误须明确拒绝，并保持整份虚构业务状态不变。"""
    before = ledger_state(data)
    with pytest.raises(BusinessError) as error:
        on_day(data, day, action, **payload)
    assert error.value.code == "date_conflict"
    assert ledger_state(data) == before


@pytest.mark.parametrize("action", ["delivery.confirm", "delivery.damage"])
def test_delivery_cannot_be_processed_before_dispatch(shipment: dict, action: str) -> None:
    """5日才发出的货不能以4日确认签收或运输损失。"""
    detail = {"evidence": "虚构签收"} if action.endswith("confirm") else {"reason": "虚构损失"}
    assert_date_rejected(
        shipment, 4, action, delivery_id=shipment["delivery"]["id"], quantity="1", **detail
    )


@pytest.mark.parametrize("action", ["delivery.confirm", "delivery.damage"])
@pytest.mark.parametrize("day", [5, 6])
def test_same_day_or_later_delivery_processing_is_allowed(
    shipment: dict, action: str, day: int
) -> None:
    """同日处理与真实晚日处理继续可用，不机械要求跨日。"""
    detail = {"evidence": "虚构签收"} if action.endswith("confirm") else {"reason": "虚构损失"}
    on_day(shipment, day, action, delivery_id=shipment["delivery"]["id"], quantity="1", **detail)
    assert SalesEvent.objects.filter(store=shipment["store"]).get().business_date == date(
        2026, 10, day
    )


def test_return_cannot_precede_first_receipt(shipment: dict) -> None:
    """当前已有签收也不能把退货业务日期提前到首次签收之前。"""
    confirm(shipment, 7, "60")
    assert_date_rejected(
        shipment,
        6,
        "return.receive",
        delivery_id=shipment["delivery"]["id"],
        quantity="1",
        reason="虚构错误日期",
    )


def test_return_uses_only_quantity_confirmed_by_business_date(shipment: dict) -> None:
    """6日签10片、10日签50片时，7日不能退11片。"""
    confirm(shipment, 6, "10")
    confirm(shipment, 10, "50")
    assert_date_rejected(
        shipment,
        7,
        "return.receive",
        delivery_id=shipment["delivery"]["id"],
        quantity="11",
        reason="虚构错误数量",
    )


def test_valid_historical_partial_return_remains_allowed(shipment: dict) -> None:
    """最后签收发生在10日，不妨碍补录7日从早批签收货中退10片。"""
    confirm(shipment, 6, "10")
    confirm(shipment, 10, "50")
    receive_return(shipment, 11, "3")
    returned = receive_return(shipment, 7, "10")
    assert ReturnRecord.objects.get(pk=returned["id"]).business_date == date(2026, 10, 7)
    assert Delivery.objects.get(pk=shipment["delivery"]["id"]).confirmed_quantity == Decimal(60)
    assert SalesOrderLine.objects.get(pk=shipment["order"]["line_id"]).returned_quantity == Decimal(
        13
    )


@pytest.mark.parametrize("new_day", [6, 8])
def test_partial_return_does_not_reuse_existing_return_quantity(
    shipment: dict, new_day: int
) -> None:
    """7日已退8片后，补录6日或8日退3片都不能借用10日才签收的50片。"""
    confirm(shipment, 6, "10")
    confirm(shipment, 10, "50")
    receive_return(shipment, 7, "8")
    assert_date_rejected(
        shipment,
        new_day,
        "return.receive",
        delivery_id=shipment["delivery"]["id"],
        quantity="3",
        reason="虚构重复占用历史签收",
    )


@pytest.mark.parametrize("action", ["return.inspect", "return.credit"])
def test_inspection_and_credit_cannot_precede_return(shipment: dict, action: str) -> None:
    """退货8日才入库，检验和退价都不能倒填为7日。"""
    confirm(shipment, 6, "60")
    returned = receive_return(shipment, 8, "4")
    if action == "return.credit":
        on_day(shipment, 8, "return.inspect", return_id=returned["id"], result="saleable")
    detail = {"result": "saleable"} if action == "return.inspect" else {}
    assert_date_rejected(shipment, 7, action, return_id=returned["id"], **detail)


def test_credit_cannot_precede_inspection(shipment: dict) -> None:
    """有明确检验库存流水时，退价日期不能早于该检验日期。"""
    confirm(shipment, 6, "60")
    returned = receive_return(shipment, 7, "4")
    on_day(shipment, 9, "return.inspect", return_id=returned["id"], result="saleable")
    assert_date_rejected(shipment, 8, "return.credit", return_id=returned["id"])


@pytest.mark.parametrize("days", [(6, 6, 6), (7, 8, 9)])
def test_return_inspection_credit_allow_same_day_and_later_days(
    shipment: dict, days: tuple[int, int, int]
) -> None:
    """同日完成和依次跨日完成退货流程都保留原价款与实物流。"""
    confirm(shipment, 6, "60")
    returned = receive_return(shipment, days[0], "4")
    on_day(shipment, days[1], "return.inspect", return_id=returned["id"], result="saleable")
    credited = on_day(shipment, days[2], "return.credit", return_id=returned["id"])
    assert credited["credited"] is True
    assert Decimal(credited["amount"]) == Decimal(256)
