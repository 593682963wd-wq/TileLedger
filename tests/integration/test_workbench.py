"""隔离PostgreSQL验证待办口径、搜索与权限。"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from apps.catalog.models import Product
from apps.core.models import Membership, Store
from apps.finance.models import CashAccount, MoneyEvent
from apps.sales.models import Customer, SalesEvent, SalesOrder, SalesOrderLine
from apps.web.workbench import (
    build_workbench,
    filter_orders,
    order_progress,
    visible_orders,
)
from tests.integration.test_dashboard_summary import create_position

pytestmark = [pytest.mark.integration, pytest.mark.django_db]
DAY = date(2026, 10, 13)


@dataclass
class WorkbenchData:
    """测试专用门店及岗位关系。"""

    store: Store
    members: dict[str, Membership]


@pytest.fixture
def shop(settings: Any) -> WorkbenchData:
    """只在隔离测试库制造数据，关闭自动登录避免岗位身份被替代。"""
    assert connection.vendor == "postgresql"
    assert str(connection.settings_dict["NAME"]).startswith("test_")
    settings.DEMO_AUTO_LOGIN = False
    store = Store.objects.create(name="待办虚构门店")
    members = {}
    for role in ("owner", "finance", "sales", "sales2", "warehouse", "driver"):
        user = User.objects.create_user(username=f"workbench-{role}")
        members[role] = Membership.objects.create(
            store=store, user=user, role="sales" if role == "sales2" else role
        )
    return WorkbenchData(store, members)


def make_order(member: Membership, number: str = "T-001", name: str = "示例顾客甲") -> SalesOrder:
    """创建虚构合同，金额1000元本身不能形成待收款。"""
    customer = Customer.objects.create(
        store=member.store, name=name, phone="DEMO-555-0101", created_by=member.user
    )
    return SalesOrder.objects.create(
        store=member.store,
        customer=customer,
        number=number,
        created_by=member.user,
        total_amount=Decimal("1000"),
        business_date=DAY,
    )


def make_line(order: SalesOrder, unit: str = "片", delivered: str = "0") -> SalesOrderLine:
    """基础单位各自独立，不能把洁具件数和瓷砖片数相加。"""
    product = Product.objects.create(
        store=order.store, name="瓷砖" if unit == "片" else "洁具", sku=str(uuid4()), base_unit=unit
    )
    return SalesOrderLine.objects.create(
        store=order.store,
        order=order,
        product=product,
        quantity=Decimal("10"),
        delivered_quantity=Decimal(delivered),
        unit_price=Decimal("100"),
        net_amount=Decimal("1000"),
        pricing_unit="piece",
        pricing_quantity=Decimal("10"),
    )


def revenue(order: SalesOrder, amount: str) -> None:
    """为隔离反例添加真实收入事件；特殊成本数用于泄漏检测。"""
    SalesEvent.objects.create(
        store=order.store,
        order=order,
        kind="delivery",
        business_date=DAY,
        revenue=Decimal(amount),
        cost=Decimal("789.13"),
        command_id=uuid4(),
    )


def money(order: SalesOrder, amount: str, kind: str = "receipt") -> None:
    """资金流水保留正负号；退款不是第二次减销售额。"""
    account, _ = CashAccount.objects.get_or_create(store=order.store, name="测试", channel="cash")
    MoneyEvent.objects.create(
        store=order.store,
        order=order,
        account=account,
        amount=Decimal(amount),
        kind=kind,
        business_date=DAY,
        command_id=uuid4(),
        evidence="隔离测试",
    )


def get_page(member: Membership, url: str) -> Any:
    """使用指定岗位及门店读取真实路由。"""
    client = Client()
    client.force_login(member.user)
    session = client.session
    session["store_id"] = str(member.store_id)
    session.save()
    return client.get(url)


def test_receivable_uses_net_revenue_not_contract_and_avoids_join_product(
    shop: WorkbenchData,
) -> None:
    """两笔收入与三笔收退款不应相乘；费用流水不参与待收款。"""
    order = make_order(shop.members["sales"])
    revenue(order, "600")
    revenue(order, "-100")
    money(order, "200")
    money(order, "100")
    money(order, "-50", "refund")
    money(order, "-9000", "expense")
    assert build_workbench(shop.members["owner"]) == {
        "receivable_count": 1,
        "receivable_amount": "250.00",
        "dispatch_count": 0,
    }
    prepaid = make_order(shop.members["sales"], "PREPAID")
    money(prepaid, "200")
    assert (
        order_progress(shop.members["sales"], visible_orders(shop.members["sales"]))[
            prepaid.pk
        ].receivable
        == 0
    )
    # 已退款但销售已全额冲回，不会凭合同再次生成欠款。
    revenue(order, "-500")
    money(order, "-250", "refund")
    assert build_workbench(shop.members["owner"])["receivable_count"] == 0


def test_dispatch_subtracts_current_transit_and_returns_do_not_auto_reopen(
    shop: WorkbenchData,
) -> None:
    """部分签收、剩余在途不再算待发；退货和取消也不新增待发。"""
    member = shop.members["sales"]
    order = make_order(member)
    line = make_line(order, delivered="4")
    position = create_position(shop.store, "片", "6", state="in_transit")
    position.order_line = line
    position.save()
    projected = order_progress(member, visible_orders(member))[order.pk]
    assert not projected.to_ship
    assert "已签收4片，在途6片" in projected.progress
    position.quantity = Decimal("3")
    position.save()
    assert build_workbench(member)["dispatch_count"] == 1
    assert "待发3片" in order_progress(member, visible_orders(member))[order.pk].progress
    line.delivered_quantity = Decimal("10")
    line.returned_quantity = Decimal("2")
    line.save()
    position.quantity = Decimal("0")
    position.save()
    assert build_workbench(member)["dispatch_count"] == 0
    assert "已退2片" in order_progress(member, visible_orders(member))[order.pk].progress
    other = make_order(member, "CANCELLED")
    make_line(other)
    other.status = "cancelled"
    other.save()
    assert build_workbench(member)["dispatch_count"] == 0


def test_mixed_units_are_per_line(shop: WorkbenchData) -> None:
    """片和件保留各自商品和数量。"""
    member = shop.members["sales"]
    order = make_order(member)
    make_line(order)
    make_line(order, "件")
    value = order_progress(member, visible_orders(member))[order.pk].progress
    assert "瓷砖：已签收0片，待发10片" in value
    assert "洁具：已签收0件，待发10件" in value
    assert "20" not in value


def test_permissions_and_search_scope_before_counts(shop: WorkbenchData) -> None:
    """两个销售互不可见，同销售跨店也隔离；老板与财务看到本店合计。"""
    own = make_order(shop.members["sales"], "OWN")
    other = make_order(shop.members["sales2"], "OTHER", "别人客户")
    foreign_store = Store.objects.create(name="外店")
    foreign_member = Membership.objects.create(
        store=foreign_store, user=shop.members["sales"].user, role="sales"
    )
    foreign = make_order(foreign_member, "FOREIGN", "外店客户")
    for item in (own, other, foreign):
        revenue(item, "300")
        make_line(item)
    for role in ("owner", "finance"):
        assert build_workbench(shop.members[role])["receivable_amount"] == "600.00"
    for role in ("sales", "sales2"):
        assert build_workbench(shop.members[role])["receivable_amount"] == "300.00"
    response = get_page(shop.members["sales"], "/orders/?q=客户&status=to_collect")
    assert response.context["order_filter"]["total"] == 0
    assert all(tab["count"] == 0 for tab in response.context["order_filter"]["tabs"])
    assert response.context["records"] == []
    assert not any(secret in response.content.decode() for secret in ("FOREIGN", "OTHER", "789.13"))
    for role in ("warehouse", "driver"):
        assert get_page(shop.members[role], "/orders/").status_code == 403


@pytest.mark.parametrize("term", ["示例顾客甲", "DEMO-555-0101", "T-001"])
def test_search_filters_and_tab_urls_preserve_each_other(shop: WorkbenchData, term: str) -> None:
    """名称、手机号和单号都支持，切换页签保留关键词。"""
    member = shop.members["sales"]
    order = make_order(member)
    make_line(order)
    revenue(order, "500")
    selected, _, meta = filter_orders(member, f" {term} ", "to_ship")
    assert [item.pk for item in selected] == [order.pk]
    assert meta["status"] == "to_ship"
    assert meta["shown"] == meta["total"] == 1
    assert [tab["count"] for tab in meta["tabs"]] == [1, 1, 1]
    for tab in meta["tabs"]:
        assert parse_qs(urlparse(tab["url"]).query)["q"] == [term]
    assert filter_orders(member, term, "unknown")[2]["status"] == "all"


def test_limit_does_not_truncate_workbench_or_tab_totals(shop: WorkbenchData) -> None:
    """列表最多100条，首页和页签仍统计全部101条。"""
    member = shop.members["sales"]
    first = make_order(member)
    revenue(first, "1")
    customer = first.customer
    for index in range(100):
        order = SalesOrder.objects.create(
            store=shop.store,
            customer=customer,
            number=f"LIMIT-{index}",
            created_by=member.user,
            total_amount=Decimal("1"),
            business_date=DAY,
        )
        revenue(order, "1")
    _, _, meta = filter_orders(member, status="to_collect")
    assert meta["shown"] == 100 and meta["total"] == 101 and meta["limited"]
    assert build_workbench(member)["receivable_count"] == 101


def test_get_is_read_only_for_business_and_projection_never_reads_cost(shop: WorkbenchData) -> None:
    """GET只更新会话，不写业务表；新增查询明确不选择成本列。"""
    member = shop.members["sales"]
    order = make_order(member)
    make_line(order)
    revenue(order, "500")
    with CaptureQueriesContext(connection) as queries:
        meta = build_workbench(member)
        orders, _, _ = filter_orders(member)
    assert meta["receivable_amount"] == "500.00" and len(orders) == 1
    assert len(queries) <= 13
    for item in queries.captured_queries:
        sql = item["sql"].lower()
        assert '"cost"' not in sql and '"loss"' not in sql and '"value"' not in sql
    with CaptureQueriesContext(connection) as queries:
        response = get_page(member, "/orders/?status=to_collect")
    assert response.status_code == 200
    assert response.context["records"][0]["receivable"] == "¥500.00"
    assert response.context["records"][0]["customer_name"] == "示例顾客甲"
    for item in queries.captured_queries:
        sql = item["sql"].lower()
        if sql.lstrip().startswith(("insert", "update", "delete")):
            assert '"django_session"' in sql or '"auth_user"' in sql
    assert get_page(member, "/").context["workbench"]["receivable_count"] == 1
