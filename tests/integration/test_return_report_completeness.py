"""验证退货入库与退价之间的利润完整性。"""

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from apps.core.commands import execute_command
from apps.core.models import AccountingPeriod, Membership, Store
from apps.delivery.models import ReturnRecord
from apps.reporting.selectors import order_summary, period_report
from apps.sales.models import SalesEvent
from tests.integration.test_s01_inventory import prepare
from tests.integration.test_s01_inventory import trade as trade

pytestmark = [pytest.mark.integration, pytest.mark.django_db]
DAY = date(2026, 10, 5)


def prepare_return(trade: tuple, result: str = "saleable") -> dict:
    """用真实命令建立签收60片后退回4片的虚构业务，停在退价前。"""
    data = prepare(trade)
    run, store, order = data["run"], data["store"], data["order"]
    run(
        "inventory.reserve",
        line_id=order["line_id"],
        warehouse_id=data["warehouse"]["id"],
        batch_id=data["receipt"]["batch_id"],
        quantity="60",
    )
    delivery = run("order.dispatch", order_id=order["id"], line_id=order["line_id"], quantity="60")
    run("delivery.confirm", delivery_id=delivery["id"], quantity="60", evidence="虚构签收")
    run(
        "period.review",
        payroll_complete=True,
        expenses_complete=True,
        cash_complete=True,
        reason="虚构场景无工资及其他费用，逐项复核",
    )
    store.refresh_from_db()
    assert period_report(store, DAY, DAY)["operating_profit"] == "2350.00"
    returned = run("return.receive", delivery_id=delivery["id"], quantity="4", reason="虚构余砖")
    if result != "inspection":
        run("return.inspect", return_id=returned["id"], result=result)
    return {**data, "returned": returned}


@pytest.mark.parametrize("result", ["inspection", "saleable", "damaged"])
def test_uncredited_return_keeps_profit_incomplete(trade: tuple, result: str) -> None:
    """退回成本已经恢复而退价未确认时，不把暂时增加的利润显示为完整。"""
    data = prepare_return(trade, result)
    event_count = SalesEvent.objects.count()
    report = period_report(data["store"], DAY, DAY)
    summary = order_summary(data["store"], data["order"]["id"])
    assert report["complete"] is False
    assert report["operating_profit"] is None
    assert any("退价尚未确认" in warning for warning in report["warnings"])
    assert any("退价尚未确认" in warning for warning in summary["warnings"])
    # 只读提示不得自动批准退价，也不能通过重算改动已确认事件。
    assert SalesEvent.objects.count() == event_count
    assert ReturnRecord.objects.get(pk=data["returned"]["id"]).credited is False


@pytest.mark.parametrize("result,profit", [("saleable", "2204.00"), ("damaged", "2094.00")])
def test_credit_restores_completeness_once(trade: tuple, result: str, profit: str) -> None:
    """退价后恢复完整性，收入只冲减一次，成本和损失沿用原实物流。"""
    data = prepare_return(trade, result)
    data["run"]("return.credit", return_id=data["returned"]["id"])
    report = period_report(data["store"], DAY, DAY)
    summary = order_summary(data["store"], data["order"]["id"])
    assert report["complete"] is True
    assert report["operating_profit"] == profit
    assert Decimal(report["revenue"]) == Decimal("3744")
    assert not any("退价尚未确认" in warning for warning in report["warnings"])
    assert not any("退价尚未确认" in warning for warning in summary["warnings"])


def test_pending_return_does_not_block_another_store(trade: tuple) -> None:
    """未退价提示严格限定本店，不泄露也不阻塞另一门店。"""
    prepare_return(trade)
    other = Store.objects.create(
        name="另一虚构门店",
        is_demo=True,
        settings={
            "payroll_complete_months": ["2026-10"],
            "expenses_complete_months": ["2026-10"],
        },
    )
    report = period_report(other, DAY, DAY)
    assert report["complete"] is True
    assert not any("退价尚未确认" in warning for warning in report["warnings"])


def test_later_credit_keeps_closed_report_incomplete(
    trade: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    """十月未退价状态封存后，十一月退价不得无声改写十月完整性。"""
    data = prepare_return(trade)
    store = data["store"]
    user = Membership.objects.get(store=store, role="owner").user
    monkeypatch.setattr("apps.core.commands.timezone.localdate", lambda: date(2026, 11, 1))
    execute_command(
        user, store.id, "period.close", uuid4(), date(2026, 10, 31), {"reason": "虚构截止封存"}
    )
    sealed = AccountingPeriod.objects.get(store=store, month=date(2026, 10, 1)).snapshot
    assert sealed["complete"] is False
    assert sealed["operating_profit"] is None
    assert any("退价尚未确认" in warning for warning in sealed["warnings"])
    execute_command(
        user,
        store.id,
        "return.credit",
        uuid4(),
        date(2026, 11, 1),
        {"return_id": data["returned"]["id"]},
    )
    assert period_report(store, date(2026, 10, 1), date(2026, 10, 31)) == sealed
