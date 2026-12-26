"""独立PostgreSQL验证每日趋势、当前片数与封存隔离。"""

import json
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.catalog.models import Product
from apps.core.models import AccountingPeriod, Membership, Store
from apps.finance.models import CashAccount, MoneyEvent
from apps.inventory.models import CostLayer, PhysicalBatch, StockPosition, Warehouse
from apps.purchasing.models import PurchaseOrder, Receipt, Supplier
from apps.reporting.selectors import period_report
from apps.sales.models import Customer, SalesEvent, SalesOrder
from apps.web.insights import build_insights

pytestmark = [pytest.mark.integration, pytest.mark.django_db]
START = date(2026, 10, 3)
END = date(2026, 10, 5)


@dataclass
class InsightData:
    """仅测试库的门店、岗位及订单标识，不引用已有运行账本。"""

    store: Store
    other_store: Store
    members: dict[str, Membership]
    own_order: SalesOrder


def add_stock(
    store: Store, unit: str, state: str, quantity: str, reserved: str = "0"
) -> StockPosition:
    """构造各种基础单位和去向反例，金额留空避免测试误用成本。"""
    product = Product.objects.create(store=store, name="虚构库存", sku=str(uuid4()), base_unit=unit)
    supplier = Supplier.objects.create(store=store, name="虚构供应商")
    purchase = PurchaseOrder.objects.create(
        store=store, supplier=supplier, product=product, quantity=Decimal(quantity)
    )
    receipt = Receipt.objects.create(
        store=store,
        purchase=purchase,
        quantity=Decimal(quantity),
        business_date=END,
        command_id=uuid4(),
    )
    batch = PhysicalBatch.objects.create(
        store=store, product=product, batch_code=str(uuid4()), color_code="模拟", grade="模拟"
    )
    layer = CostLayer.objects.create(
        store=store, receipt=receipt, batch=batch, received_quantity=Decimal(quantity)
    )
    warehouse = Warehouse.objects.create(store=store, name="虚构仓库")
    return StockPosition.objects.create(
        store=store,
        layer=layer,
        warehouse=warehouse,
        state=state,
        quantity=Decimal(quantity),
        reserved_quantity=Decimal(reserved),
    )


@pytest.fixture
def insight_data(settings: object, monkeypatch: pytest.MonkeyPatch) -> InsightData:
    """固定业务日期和环境，在隔离PostgreSQL内准备真实ORM边界数据。"""
    assert connection.vendor == "postgresql"
    database_name = connection.settings_dict["NAME"]
    assert isinstance(database_name, str) and database_name.startswith("test_")
    setattr(settings, "DEMO_AUTO_LOGIN", False)
    monkeypatch.setattr(timezone, "localdate", lambda: END)
    store = Store.objects.create(name="趋势虚构店")
    other_store = Store.objects.create(name="不可读别店")
    members = {}
    for role in ("owner", "finance", "sales", "warehouse", "driver"):
        user = get_user_model().objects.create_user(username=f"insight-{role}")
        members[role] = Membership.objects.create(store=store, user=user, role=role)
    other_user = get_user_model().objects.create_user(username="insight-other-sales")
    Membership.objects.create(store=store, user=other_user, role="sales")
    customer = Customer.objects.create(store=store, name="虚构客户")
    own_order = SalesOrder.objects.create(
        store=store,
        customer=customer,
        number="OWN",
        created_by=members["sales"].user,
        total_amount="1000",
        business_date=START,
    )
    other_order = SalesOrder.objects.create(
        store=store,
        customer=customer,
        number="OTHER",
        created_by=other_user,
        total_amount="1000",
        business_date=START,
    )
    account = CashAccount.objects.create(store=store, name="虚构资金", channel="cash")
    for order, day, revenue in [
        (own_order, START, "100"),
        (own_order, START, "-25"),
        (own_order, START + timedelta(days=1), "120"),
        (own_order, START + timedelta(days=1), "-120"),
        (own_order, END, "0"),
        (other_order, START, "200"),
        (own_order, START - timedelta(days=1), "999"),
        (own_order, END + timedelta(days=1), "999"),
    ]:
        SalesEvent.objects.create(
            store=store,
            order=order,
            kind="credit" if Decimal(revenue) < 0 else "delivery",
            business_date=day,
            revenue=Decimal(revenue),
            cost=Decimal("891.23"),
            command_id=uuid4(),
        )
    for order, day, kind, amount in [
        (own_order, START, "receipt", "80"),
        (own_order, START, "refund", "-10"),
        (own_order, START + timedelta(days=1), "refund", "-40"),
        (other_order, START, "receipt", "90"),
        (own_order, START, "transfer", "9000"),
        (own_order, START, "expense", "-4000"),
        (own_order, START - timedelta(days=1), "receipt", "999"),
        (own_order, END + timedelta(days=1), "receipt", "999"),
    ]:
        MoneyEvent.objects.create(
            store=store,
            account=account,
            order=order,
            kind=kind,
            amount=Decimal(amount),
            business_date=day,
            command_id=uuid4(),
            evidence="隔离测试登记",
        )
    foreign_customer = Customer.objects.create(store=other_store, name="别店客户")
    foreign_order = SalesOrder.objects.create(
        store=other_store,
        customer=foreign_customer,
        number="FOREIGN",
        created_by=members["sales"].user,
        total_amount="99999",
        business_date=START,
    )
    foreign_account = CashAccount.objects.create(store=other_store, name="别店资金", channel="cash")
    SalesEvent.objects.create(
        store=other_store,
        order=foreign_order,
        kind="delivery",
        revenue="99999",
        business_date=START,
        command_id=uuid4(),
    )
    MoneyEvent.objects.create(
        store=other_store,
        account=foreign_account,
        order=foreign_order,
        kind="receipt",
        amount="99999",
        business_date=START,
        command_id=uuid4(),
        evidence="别店不能混入",
    )
    for unit, state, quantity, reserved in [
        ("片", "saleable", "100", "20"),
        ("片", "saleable", "50", "5"),
        ("片", "in_transit", "30", "0"),
        ("片", "transfer", "40", "0"),
        ("片", "inspection", "10", "0"),
        ("片", "damaged", "6", "0"),
        ("片", "sold", "1000", "0"),
        ("件", "saleable", "10000", "200"),
        ("㎡", "saleable", "10000", "0"),
    ]:
        add_stock(store, unit, state, quantity, reserved)
    add_stock(other_store, "片", "saleable", "99999")
    mismatched_position = add_stock(store, "片", "saleable", "900")
    mismatched_product = mismatched_position.layer.batch.product
    mismatched_product.store = other_store
    mismatched_product.save(update_fields=["store"])
    return InsightData(store=store, other_store=other_store, members=members, own_order=own_order)


def test_daily_owner_signed_amounts_and_report_reconcile(insight_data: InsightData) -> None:
    """图上每日累计严格勾稽同日原报表，包含贷项与退款且不混入其它资金种类。"""
    result = build_insights(insight_data.members["owner"], START, END)
    trend = result["trend"]
    assert trend["status"] == "ready"
    assert trend["totals"] == {"sales": "275.00", "receipts": "120.00"}
    assert [day["date"] for day in trend["days"]] == ["2026-10-03", "2026-10-04", "2026-10-05"]
    assert [day["sales"] for day in trend["days"]] == ["275.00", "0.00", "0.00"]
    assert [day["receipts"] for day in trend["days"]] == ["160.00", "-40.00", "0.00"]
    assert trend["event_count"] == 10
    assert trend["has_events"] is True
    report = period_report(insight_data.store, START, END)
    assert Decimal(trend["totals"]["sales"]) == Decimal(report["revenue"])
    assert Decimal(trend["totals"]["receipts"]) == Decimal(report["customer_net_receipts"])
    assert sum(Decimal(day["sales"]) for day in trend["days"]) == Decimal(report["revenue"])
    assert sum(Decimal(day["receipts"]) for day in trend["days"]) == Decimal(
        report["customer_net_receipts"]
    )


def test_sales_only_visible_orders_and_zero_with_events(insight_data: InsightData) -> None:
    """本人趋势排除别经办和别店，净额零仍保留登记计数。"""
    result = build_insights(insight_data.members["sales"], START, END)
    assert result["scope_label"] == "本人"
    trend = result["trend"]
    assert trend["totals"] == {"sales": "75.00", "receipts": "30.00"}
    assert trend["event_count"] == 8
    zero_day = trend["days"][1]
    assert zero_day["sales"] == "0.00" and zero_day["sales_count"] == 2
    assert zero_day["has_events"] is True
    assert trend["days"][2]["sales_count"] == 1
    encoded = json.dumps(result, ensure_ascii=False)
    for secret in ("99999", "891.23", '"cost"', '"profit"', "别店客户"):
        assert secret not in encoded


def test_current_stock_piece_states_and_reservations(insight_data: InsightData) -> None:
    """库存分组只合基础片数，可卖与留货互斥且永远显示现在。"""
    result = build_insights(insight_data.members["owner"], date(2025, 1, 1), date(2025, 1, 3))
    inventory = result["inventory"]
    assert inventory["status"] == "ready"
    assert inventory["label"] == "现在的瓷砖库存"
    assert "不代表所选日期历史库存" in inventory["message"]
    assert inventory["as_of"]
    assert {row["key"]: row["quantity"] for row in inventory["items"]} == {
        "saleable": "125",
        "reserved": "25",
        "in_transit": "30",
        "transfer": "40",
        "inspection": "10",
        "damaged": "6",
    }
    assert all(row["unit"] == "片" for row in inventory["items"])
    # 当前销售查货有权看店内片数，与本人金额范围不同。
    assert (
        build_insights(insight_data.members["sales"], START, END)["inventory"]["items"]
        == inventory["items"]
    )


@pytest.mark.parametrize("days", [7, 30])
def test_default_homepage_window_and_blank_days(insight_data: InsightData, days: int) -> None:
    """首页只用7/30天窗口，空白日零带has_events=false而不推断无生意。"""
    result = build_insights(insight_data.members["owner"], days=days)
    assert result["end"] == END.isoformat()
    assert result["start"] == (END - timedelta(days=days - 1)).isoformat()
    assert len(result["trend"]["days"]) == days
    blank_day = result["trend"]["days"][0]
    assert blank_day["sales"] == blank_day["receipts"] == "0.00"
    assert blank_day["sales_count"] == blank_day["receipt_count"] == 0
    assert blank_day["has_events"] is False
    assert "不代表没有生意" in result["trend"]["message"]


def test_all_zero_empty_range_and_stock_json(insight_data: InsightData) -> None:
    """空门店返回可渲染零图，不伪造登记或非JSON金额对象。"""
    empty_store = Store.objects.create(name="空白测试门店")
    empty_member = Membership.objects.create(
        store=empty_store, user=insight_data.members["owner"].user, role="owner"
    )
    result = build_insights(empty_member, START, END)
    assert result["trend"]["totals"] == {"sales": "0.00", "receipts": "0.00"}
    assert result["trend"]["event_count"] == 0
    assert result["trend"]["has_events"] is False
    assert all(not day["has_events"] for day in result["trend"]["days"])
    assert all(row["quantity"] == "0" for row in result["inventory"]["items"])
    assert json.loads(json.dumps(result)) == result


@pytest.mark.parametrize("role", ["warehouse", "driver"])
def test_roles_cannot_read_money_trend(insight_data: InsightData, role: str) -> None:
    """仓管/司机没有资金趋势，司机也不拿全店库存图。"""
    with CaptureQueriesContext(connection) as captured:
        result = build_insights(insight_data.members[role], START, END)
    assert result["trend"]["status"] == "forbidden"
    assert result["trend"]["days"] == []
    assert result["trend"]["has_events"] is None
    assert result["trend"]["event_count"] is None
    assert not any(
        '"sales_salesevent"' in row["sql"] or '"finance_moneyevent"' in row["sql"]
        for row in captured
    )
    assert result["inventory"]["status"] == ("ready" if role == "warehouse" else "forbidden")


def test_finance_same_readonly_totals_as_owner(insight_data: InsightData) -> None:
    """财务与店主在相同店内范围看到一致登记净额。"""
    owner = build_insights(insight_data.members["owner"], START, END)
    finance = build_insights(insight_data.members["finance"], START, END)
    assert finance["trend"] == owner["trend"]


@pytest.mark.parametrize("inactive", ["membership", "user"])
def test_inactive_identity_gets_no_graph_data(insight_data: InsightData, inactive: str) -> None:
    """活动状态不符时不投影金额或全店库存，也不读取其事件来源。"""
    member = insight_data.members["owner"]
    if inactive == "membership":
        member.is_active = False
        member.save(update_fields=["is_active"])
    else:
        member.user.is_active = False
        member.user.save(update_fields=["is_active"])
    with CaptureQueriesContext(connection) as captured:
        result = build_insights(member, START, END)
    assert result["trend"]["status"] == result["inventory"]["status"] == "forbidden"
    assert result["inventory"]["items"] == []
    assert not any(
        '"sales_salesevent"' in row["sql"] or '"finance_moneyevent"' in row["sql"]
        for row in captured
    )


@pytest.mark.parametrize(
    "start,end", [(START, END), (date(2026, 9, 1), END), (date(2026, 10, 1), date(2026, 10, 31))]
)
def test_closed_month_does_not_rebuild_daily_history(
    insight_data: InsightData, start: date, end: date
) -> None:
    """包含封存月的部分/跨月/整月范围都不以当前事件假造历史曲线。"""
    snapshot = {
        "start": "2026-10-01",
        "end": "2026-10-31",
        "locked": True,
        "revenue": "777.00",
        "customer_net_receipts": "888.00",
    }
    period = AccountingPeriod.objects.create(
        store=insight_data.store, month=date(2026, 10, 1), status="closed", snapshot=snapshot
    )
    with CaptureQueriesContext(connection) as captured:
        result = build_insights(insight_data.members["owner"], start, end)
    assert result["trend"]["status"] == "closed"
    assert result["trend"]["message"] == "已封存月份请看月报，暂不能看逐日变化。"
    assert result["trend"]["days"] == []
    assert result["trend"]["totals"] == {"sales": "", "receipts": ""}
    assert result["trend"]["has_events"] is None
    assert not any(
        '"sales_salesevent"' in row["sql"] or '"finance_moneyevent"' in row["sql"]
        for row in captured
    )
    assert result["inventory"]["status"] == "ready"
    assert "现在" in result["inventory"]["label"]
    period.refresh_from_db()
    assert period.snapshot == snapshot
    assert period_report(insight_data.store, date(2026, 10, 1), date(2026, 10, 31)) == snapshot


def test_other_store_closed_period_does_not_block(insight_data: InsightData) -> None:
    """封存闸门也必须按门店隔离。"""
    AccountingPeriod.objects.create(
        store=insight_data.other_store, month=date(2026, 10, 1), status="closed"
    )
    assert build_insights(insight_data.members["owner"], START, END)["trend"]["status"] == "ready"


@pytest.mark.parametrize("span,status", [(366, "ready"), (367, "too_long")])
def test_maximum_date_span(insight_data: InsightData, span: int, status: str) -> None:
    """最多366个含首尾日期的日点，更长范围没有虚构补图。"""
    result = build_insights(insight_data.members["owner"], END - timedelta(days=span - 1), END)
    assert result["trend"]["status"] == status
    assert len(result["trend"]["days"]) == (366 if status == "ready" else 0)
    if status == "too_long":
        assert result["trend"]["has_events"] is None
        assert result["trend"]["totals"] == {"sales": "", "receipts": ""}


def test_invalid_dates_and_default_window(insight_data: InsightData) -> None:
    """反向日期和不支持的首页窗口返回清楚拒绝状态。"""
    assert (
        build_insights(insight_data.members["owner"], END, START)["trend"]["status"]
        == "invalid_range"
    )
    assert (
        build_insights(insight_data.members["owner"], days=365)["trend"]["status"]
        == "invalid_range"
    )


def test_insights_queries_never_write_business_data(insight_data: InsightData) -> None:
    """只读投影没有写SQL、追加事件、初始化或更新快照副作用。"""
    with CaptureQueriesContext(connection) as captured:
        result = build_insights(insight_data.members["owner"], START, END)
    assert result["trend"]["status"] == "ready"
    assert not any(
        row["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for row in captured
    )
