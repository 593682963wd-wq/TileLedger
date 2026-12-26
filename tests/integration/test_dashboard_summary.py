"""真实PostgreSQL验证首页只读摘要与经办隔离。"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.catalog.models import Product
from apps.core.models import Membership, Store
from apps.finance.models import CashAccount, MoneyEvent
from apps.inventory.models import CostLayer, PhysicalBatch, StockPosition, Warehouse
from apps.purchasing.models import PurchaseOrder, Receipt, Supplier
from apps.sales.models import Customer, SalesEvent, SalesOrder

pytestmark = [pytest.mark.integration, pytest.mark.django_db]
TODAY = date(2026, 10, 5)


@dataclass
class DashboardData:
    """仅在测试库构造跨门店、跨经办和跨业务日期反例。"""

    store: Store
    users: dict[str, User]
    own_order: SalesOrder


def create_position(
    store: Store,
    unit: str,
    quantity: str,
    reserved: str = "0",
    state: str = "saleable",
) -> StockPosition:
    """构造独立测试库存链，不使用实际演示账本或初始化命令。"""
    key = str(uuid4())
    product = Product.objects.create(store=store, name="模拟库存", sku=key, base_unit=unit)
    supplier = Supplier.objects.create(store=store, name="模拟供应商")
    purchase = PurchaseOrder.objects.create(
        store=store, supplier=supplier, product=product, quantity=Decimal(quantity)
    )
    receipt = Receipt.objects.create(
        store=store,
        purchase=purchase,
        quantity=Decimal(quantity),
        business_date=TODAY,
        command_id=uuid4(),
    )
    batch = PhysicalBatch.objects.create(
        store=store, product=product, batch_code=key, color_code="模拟色", grade="模拟等级"
    )
    layer = CostLayer.objects.create(
        store=store, receipt=receipt, batch=batch, received_quantity=Decimal(quantity)
    )
    warehouse = Warehouse.objects.create(store=store, name="模拟仓库")
    return StockPosition.objects.create(
        store=store,
        layer=layer,
        warehouse=warehouse,
        state=state,
        quantity=Decimal(quantity),
        reserved_quantity=Decimal(reserved),
    )


@pytest.fixture
def dashboard_data(settings: object, monkeypatch: pytest.MonkeyPatch) -> DashboardData:
    """固定今日，并显式关闭自动登录以独立检验岗位数据范围。"""
    assert connection.vendor == "postgresql"
    database_name = connection.settings_dict["NAME"]
    assert isinstance(database_name, str) and database_name.startswith("test_")
    setattr(settings, "DEMO_AUTO_LOGIN", False)
    monkeypatch.setattr(timezone, "localdate", lambda: TODAY)
    store = Store.objects.create(name="首页摘要虚构店")
    users = {}
    for role in ("owner", "finance", "sales", "warehouse", "driver"):
        user = get_user_model().objects.create_user(username=f"summary-{role}")
        Membership.objects.create(store=store, user=user, role=role)
        users[role] = user
    other_sales = get_user_model().objects.create_user(username="summary-other-sales")
    Membership.objects.create(store=store, user=other_sales, role="sales")
    customer = Customer.objects.create(store=store, name="本人虚构客户", created_by=users["sales"])
    other_customer = Customer.objects.create(
        store=store, name="别销售客户不可泄漏", created_by=other_sales
    )
    recent_base = timezone.make_aware(datetime(2026, 10, 5, 12))
    own_order = None
    other_order = None
    for index, (number, creator, client, status) in enumerate(
        [
            ("OWN-OLD", users["sales"], customer, "confirmed"),
            ("OTHER-OLD", other_sales, other_customer, "confirmed"),
            ("OWN-MIDDLE", users["sales"], customer, "in_transit"),
            ("OTHER-LAST", other_sales, other_customer, "delivered"),
            ("OWN-LAST", users["sales"], customer, "cancelled"),
        ]
    ):
        order = SalesOrder.objects.create(
            store=store,
            customer=client,
            number=number,
            created_by=creator,
            total_amount=Decimal("5000"),
            business_date=TODAY - timedelta(days=1) if index == 0 else TODAY,
            status=status,
        )
        SalesOrder.objects.filter(pk=order.pk).update(
            created_at=recent_base + timedelta(minutes=index)
        )
        if index == 4:
            own_order = order
        if index == 3:
            other_order = order
    assert own_order is not None and other_order is not None
    account = CashAccount.objects.create(store=store, name="模拟现金", channel="cash")
    for order, business_date, revenue in [
        (own_order, TODAY, "1000"),
        (own_order, TODAY, "-200"),
        (own_order, TODAY - timedelta(days=1), "900"),
        (other_order, TODAY, "2500"),
    ]:
        SalesEvent.objects.create(
            store=store,
            order=order,
            kind="credit" if Decimal(revenue) < 0 else "delivery",
            business_date=business_date,
            revenue=Decimal(revenue),
            cost=Decimal("789.01"),
            command_id=uuid4(),
        )
    for order, business_date, kind, amount in [
        (own_order, TODAY, "receipt", "600"),
        (own_order, TODAY, "refund", "-150"),
        (own_order, TODAY - timedelta(days=1), "receipt", "900"),
        (own_order, TODAY, "transfer", "10000"),
        (own_order, TODAY, "expense", "-7000"),
        (other_order, TODAY, "receipt", "1000"),
    ]:
        MoneyEvent.objects.create(
            store=store,
            account=account,
            order=order,
            kind=kind,
            amount=Decimal(amount),
            business_date=business_date,
            command_id=uuid4(),
            evidence="模拟测试凭据",
        )
    for unit, quantity, reserved, state in [
        ("片", "100", "20", "saleable"),
        ("片", "50", "10", "saleable"),
        ("件", "77", "7", "saleable"),
        ("㎡", "90", "0", "saleable"),
        ("片", "1000", "0", "inspection"),
        ("片", "2000", "0", "in_transit"),
        ("片", "3000", "0", "damaged"),
    ]:
        create_position(store, unit, quantity, reserved, state)
    other_store = Store.objects.create(name="别店不可泄漏")
    Membership.objects.create(store=other_store, user=users["sales"], role="sales")
    foreign_customer = Customer.objects.create(store=other_store, name="别店客户不可泄漏")
    foreign_order = SalesOrder.objects.create(
        store=other_store,
        customer=foreign_customer,
        number="FOREIGN-SECRET",
        created_by=users["sales"],
        total_amount=Decimal("9999"),
        business_date=TODAY,
    )
    SalesEvent.objects.create(
        store=other_store,
        order=foreign_order,
        kind="delivery",
        business_date=TODAY,
        revenue=Decimal("9999"),
        command_id=uuid4(),
    )
    foreign_account = CashAccount.objects.create(store=other_store, name="别店资金", channel="cash")
    MoneyEvent.objects.create(
        store=other_store,
        account=foreign_account,
        order=foreign_order,
        kind="receipt",
        amount=Decimal("9999"),
        business_date=TODAY,
        command_id=uuid4(),
        evidence="模拟",
    )
    create_position(other_store, "片", "9999")
    return DashboardData(store=store, users=users, own_order=own_order)


def read_dashboard(data: DashboardData, role: str) -> Any:
    """用人工岗位会话读取真实首页路由。"""
    client = Client()
    client.force_login(data.users[role])
    # 跨店反例账号有两个合法关系，显式选择本次核验门店，避免依赖UUID排序。
    session = client.session
    session["store_id"] = str(data.store.pk)
    session.save()
    return client.get("/")


@pytest.mark.parametrize("role", ["owner", "finance"])
def test_store_registered_summary_and_recent_limit(
    dashboard_data: DashboardData, role: str
) -> None:
    """收入/实收只按今天事件，库存只合片，店内最近订单最多三条。"""
    response = read_dashboard(dashboard_data, role)
    assert response.status_code == 200
    assert response.context["is_dashboard"] is True
    metrics = response.context["dashboard_metrics"]
    assert [metric["value"] for metric in metrics] == ["¥3300.00", "¥1450.00", "120片", "5单"]
    assert [metric["label"] for metric in metrics] == [
        "今天卖出",
        "今天收款",
        "还能卖的瓷砖",
        "订单记录",
    ]
    recent = response.context["recent_orders"]
    assert [order["title"] for order in recent] == ["OWN-LAST", "OTHER-LAST", "OWN-MIDDLE"]
    assert [order["status"] for order in recent] == ["已取消", "已签收", "送货途中"]
    assert all(set(order) == {"title", "body", "url", "label", "status"} for order in recent)
    assert "FOREIGN-SECRET" not in str(recent)
    for metric in metrics:
        assert set(metric) == {"label", "value", "hint", "url"}
        assert all(isinstance(value, str) for value in metric.values())


def test_sales_only_own_registered_orders_and_events(dashboard_data: DashboardData) -> None:
    """销售本人摘要不混入其他经办或别店；库存保持同查货范围。"""
    response = read_dashboard(dashboard_data, "sales")
    assert response.status_code == 200
    metrics = response.context["dashboard_metrics"]
    assert [metric["value"] for metric in metrics] == ["¥800.00", "¥450.00", "120片", "3单"]
    assert metrics[0]["label"] == "我今天卖出"
    assert metrics[1]["label"] == "我今天收款"
    assert metrics[3]["label"] == "我的订单"
    assert all(metric["url"] in {"/orders/", "/catalog/"} for metric in metrics)
    recent = response.context["recent_orders"]
    assert [order["title"] for order in recent] == ["OWN-LAST", "OWN-MIDDLE", "OWN-OLD"]
    projection = str(metrics) + str(recent)
    for secret in ("别销售", "别店", "FOREIGN-SECRET", "789.01", "cost", "profit"):
        assert secret not in projection
    assert all(all(isinstance(value, str) for value in row.values()) for row in recent)


def test_refunds_keep_negative_net_instead_of_clamping(dashboard_data: DashboardData) -> None:
    """净退款保留负发生额，不伪造为零，也不影响签收净额。"""
    account = CashAccount.objects.get(store=dashboard_data.store)
    MoneyEvent.objects.create(
        store=dashboard_data.store,
        account=account,
        order=dashboard_data.own_order,
        kind="refund",
        amount=Decimal("-500"),
        business_date=TODAY,
        command_id=uuid4(),
        evidence="隔离测试净退款",
    )
    metrics = read_dashboard(dashboard_data, "sales").context["dashboard_metrics"]
    assert metrics[0]["value"] == "¥800.00"
    assert metrics[1]["value"] == "¥-50.00"


def test_no_today_events_zero_is_registered_activity_only(
    dashboard_data: DashboardData, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无本日事件只显示登记发生额零，不宣称完整资金或利润。"""
    monkeypatch.setattr(timezone, "localdate", lambda: TODAY + timedelta(days=1))
    metrics = read_dashboard(dashboard_data, "owner").context["dashboard_metrics"]
    assert metrics[0]["value"] == metrics[1]["value"] == "¥0.00"
    assert "签收后记销售" in metrics[0]["hint"]
    assert "已减退款，也包括预付款" in metrics[1]["hint"]
    assert metrics[2]["value"] == "120片"


def test_recorded_sales_events_can_net_to_zero(dashboard_data: DashboardData) -> None:
    """签收和贷项抵销为零仍有本日事件，不能提示为没有登记。"""
    SalesEvent.objects.create(
        store=dashboard_data.store,
        order=dashboard_data.own_order,
        kind="credit",
        business_date=TODAY,
        revenue=Decimal("-800"),
        command_id=uuid4(),
    )
    assert (
        SalesEvent.objects.filter(
            store=dashboard_data.store, order=dashboard_data.own_order, business_date=TODAY
        ).count()
        == 3
    )
    metrics = read_dashboard(dashboard_data, "sales").context["dashboard_metrics"]
    assert metrics[0]["value"] == "¥0.00"
    assert metrics[0]["hint"] == "签收后记销售，退货扣回。"
    assert "暂无登记" not in metrics[0]["hint"]


def test_empty_store_has_no_invented_recent_orders(dashboard_data: DashboardData) -> None:
    """空门店摘要保持登记数量零，最近订单列表不补模拟占位业务。"""
    empty_store = Store.objects.create(name="空白虚构测试门店")
    Membership.objects.create(store=empty_store, user=dashboard_data.users["owner"], role="owner")
    empty_data = DashboardData(
        store=empty_store, users=dashboard_data.users, own_order=dashboard_data.own_order
    )
    response = read_dashboard(empty_data, "owner")
    assert [metric["value"] for metric in response.context["dashboard_metrics"]] == [
        "¥0.00",
        "¥0.00",
        "0片",
        "0单",
    ]
    assert response.context["recent_orders"] == []


@pytest.mark.parametrize("role,path", [("warehouse", "/warehouse/"), ("driver", "/delivery/")])
def test_operational_roles_keep_original_redirect(
    dashboard_data: DashboardData, role: str, path: str
) -> None:
    """仓库/司机首页不新增销售或资金摘要。"""
    response = read_dashboard(dashboard_data, role)
    assert response.status_code == 302
    assert response["Location"] == path


def test_dashboard_reads_do_not_write_business_tables(dashboard_data: DashboardData) -> None:
    """读取摘要没有过账副作用；仅允许Django会话自身保存。"""
    client = Client()
    client.force_login(dashboard_data.users["owner"])
    with CaptureQueriesContext(connection) as captured:
        response = client.get("/")
    assert response.status_code == 200
    mutations = [
        query["sql"]
        for query in captured
        if query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    assert all('"django_session"' in statement for statement in mutations)
