"""验证中文业务页面、角色投影及CSRF/回执。"""

import uuid
from datetime import date
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from apps.catalog.models import PackagingVersion, PriceVersion, Product
from apps.core.models import CommandReceipt, Membership, Store
from apps.delivery.models import Delivery
from apps.sales.models import Customer, SalesOrder, SalesOrderLine
from apps.workforce.models import Trip, Worker, WorkOrder

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


@pytest.fixture
def web_data() -> dict:
    """独立虚构门店，不引用开发演示账本。"""
    store = Store.objects.create(name="虚构瓷砖店")
    users = {}
    for role in ("owner", "finance", "sales", "warehouse", "driver"):
        users[role] = get_user_model().objects.create_user(username=f"web-{role}")
        Membership.objects.create(store=store, user=users[role], role=role)
    product = Product.objects.create(store=store, name="米白岩纹砖", sku="MOCK-800")
    PackagingVersion.objects.create(
        store=store,
        product=product,
        pieces_per_box=4,
        area_per_piece=Decimal(".64"),
        area_basis="declared",
        effective_date=date.today(),
    )
    PriceVersion.objects.create(
        store=store,
        product=product,
        unit="piece",
        unit_price=Decimal("64"),
        effective_date=date.today(),
    )
    customer = Customer.objects.create(store=store, name="甲客户", phone="模拟电话")
    own = SalesOrder.objects.create(
        store=store,
        customer=customer,
        number="模拟销售单-A",
        created_by=users["sales"],
        total_amount=Decimal("4000"),
        business_date=date.today(),
    )
    other_customer = Customer.objects.create(store=store, name="不属于销售的客户-SECRET")
    other = SalesOrder.objects.create(
        store=store,
        customer=other_customer,
        number="无关订单-SECRET",
        created_by=users["owner"],
        total_amount=Decimal("7777"),
        business_date=date.today(),
    )
    line = SalesOrderLine.objects.create(
        store=store,
        order=own,
        product=product,
        quantity=60,
        unit_price=64,
        net_amount=3840,
        pricing_unit="piece",
        pricing_quantity=60,
    )
    delivered = Delivery.objects.create(
        store=store,
        order=own,
        line=line,
        driver=users["driver"],
        quantity=60,
        business_date=date.today(),
        command_id=uuid.uuid4(),
    )
    Delivery.objects.create(
        store=store,
        order=other,
        line=line,
        quantity=2,
        business_date=date.today(),
        command_id=uuid.uuid4(),
    )
    worker = Worker.objects.create(store=store, name="虚构司机", user=users["driver"])
    trip = Trip.objects.create(
        store=store,
        driver=worker,
        reference="虚构车次",
        business_date=date.today(),
        command_id=uuid.uuid4(),
    )
    work = WorkOrder.objects.create(store=store, trip=trip, order=own, worker=worker)
    return dict(
        store=store,
        users=users,
        own=own,
        other=other,
        delivery=delivered,
        work=work,
        product=product,
        customer=customer,
    )


def login_client(data: dict, role: str) -> Client:
    """用单岗位会话访问实际路由。"""
    client = Client()
    client.force_login(data["users"][role])
    return client


def test_owner_pages_real_models_and_print(web_data: dict) -> None:
    client = login_client(web_data, "owner")
    for path in (
        "/",
        "/catalog/",
        "/orders/",
        "/warehouse/",
        "/delivery/",
        "/finance/",
        "/reports/",
        f"/orders/{web_data['own'].pk}/",
    ):
        response = client.get(path)
        assert response.status_code == 200, (path, response.content[:200])
        assert "演示账本 · 仅含模拟数据" in response.content.decode()
        assert response["Cache-Control"] == "no-store, private"
    response = client.get(f"/orders/{web_data['own'].pk}/")
    assert "打印此页" in response.content.decode()
    assert "收了多少货款" in response.content.decode()


def test_sales_html_and_form_options_exclude_other_customers(web_data: dict) -> None:
    client = login_client(web_data, "sales")
    response = client.get("/orders/")
    assert "不属于销售的客户-SECRET" not in response.content.decode()
    assert "无关订单-SECRET" not in response.content.decode()
    assert client.get(f"/orders/{web_data['other'].pk}/").status_code == 404
    assert client.get("/finance/").status_code == 403
    assert client.get("/reports/").status_code == 403
    response = client.get("/commands/order.create/")
    assert "不属于销售的客户-SECRET" not in response.content.decode()
    response = client.get(f"/orders/{web_data['own'].pk}/")
    assert "卖出商品的成本" not in response.content.decode()
    assert "扣掉已分费用后剩下" not in response.content.decode()
    assert all("cost" not in str(item) for item in response.context["metrics"])


def test_warehouse_projection_excludes_prices(web_data: dict) -> None:
    client = login_client(web_data, "warehouse")
    assert client.get("/orders/").status_code == 403
    assert client.get("/finance/").status_code == 403
    assert client.get("/reports/").status_code == 403
    response = client.get("/warehouse/")
    assert response.status_code == 200
    assert "约定金额" not in response.content.decode()
    response = client.get("/commands/purchase.receive/")
    assert "goods_amount" not in response.context["command_form"].fields
    assert "freight_estimate" not in response.context["command_form"].fields


def test_driver_only_own_task_and_report_is_not_sale(web_data: dict) -> None:
    client = login_client(web_data, "driver")
    response = client.get("/delivery/")
    assert response.status_code == 200
    assert "无关订单-SECRET" not in response.content.decode()
    assert "不属于销售的客户-SECRET" not in response.content.decode()
    assert client.get("/catalog/").status_code == 403
    assert client.get("/commands/delivery.confirm/").status_code == 403
    response = client.post(
        "/commands/work.report/",
        {
            "command_id": str(uuid.uuid4()),
            "business_date": date.today().isoformat(),
            "work_order_id": str(web_data["work"].pk),
            "actual_quantity": "2",
            "actual_unit": "小时",
            "evidence": "虚构报工记录",
            "expected_version": "1",
        },
    )
    assert response.status_code == 200
    assert response.context["receipt"] is not None
    web_data["work"].refresh_from_db()
    assert web_data["work"].status == "reported"
    assert not web_data["own"].events.exists()


def test_post_command_error_preserves_input_and_success_replays(web_data: dict) -> None:
    client = login_client(web_data, "owner")
    command_id = str(uuid.uuid4())
    payload = {
        "command_id": command_id,
        "business_date": date.today().isoformat(),
        "name": "测试新增商品",
        "sku": "WEB-CREATE",
        "base_unit": "片",
        "quantity_step": "1",
    }
    response = client.post("/commands/product.create/", payload)
    assert response.context["receipt"] is not None
    response = client.post("/commands/product.create/", payload)
    assert response.context["receipt"]["replayed"] is True
    assert Product.objects.filter(store=web_data["store"], sku="WEB-CREATE").count() == 1
    assert CommandReceipt.objects.filter(command_id=command_id).count() == 1
    assert client.get(f"/receipts/{command_id}/").status_code == 200
    Membership.objects.filter(user=web_data["users"]["owner"]).update(role="sales")
    assert client.get(f"/receipts/{command_id}/").status_code == 403
    Membership.objects.filter(user=web_data["users"]["owner"]).update(role="owner")
    payload.update(command_id=str(uuid.uuid4()), quantity_step="0")
    response = client.post("/commands/product.create/", payload)
    assert response.context["command_form"].data["name"] == "测试新增商品"
    assert response.context["receipt"] is None
    assert response.context["command_form"].errors
    payload["command_id"] = "not-a-uuid"
    response = client.post("/commands/product.create/", payload)
    assert response.status_code == 200
    assert response.context["command_form"].errors


def test_revoked_membership_and_csrf_logout(web_data: dict) -> None:
    client = Client(enforce_csrf_checks=True)
    client.force_login(web_data["users"]["sales"])
    assert client.get("/logout/").status_code == 405
    assert client.post("/logout/").status_code == 403
    Membership.objects.filter(user=web_data["users"]["sales"]).update(is_active=False)
    assert client.get("/orders/").status_code == 403


def test_invalid_report_date_is_readable_error(web_data: dict) -> None:
    client = login_client(web_data, "owner")
    response = client.get("/reports/?start=not-date")
    assert response.status_code == 200
    assert "这次没有生成报表" in response.content.decode()


def test_chinese_forms_structure_three_lines_and_shared_expense(web_data: dict) -> None:
    """表单把两单来源归属一起提交，多商品行不丢半行。"""
    from apps.web.forms import CommandForm

    member = Membership.objects.get(store=web_data["store"], user=web_data["users"]["owner"])
    shared = {"command_id": str(uuid.uuid4()), "business_date": date.today().isoformat()}
    expense_form = CommandForm(
        "expense.allocate",
        member,
        data={
            **shared,
            "expense_id": "",
            "order_id": str(web_data["own"].id),
            "basis": "1200",
            "method": "weight",
            "second_order_id": str(web_data["other"].id),
            "second_basis": "800",
        },
    )
    # 来源为空产生明确字段错误，第二组仍独立校验，不靠JSON编辑器。
    assert not expense_form.is_valid()
    assert "second_order_id" in expense_form.fields
    order_form = CommandForm(
        "order.create",
        member,
        data={
            **shared,
            "customer_id": str(web_data["customer"].id),
            "product_id": str(web_data["product"].id),
            "quantity": "60",
            "unit_price": "64",
            "pricing_unit": "piece",
            "service_amount": "160",
            "discount": "0",
            "line2_product_id": str(web_data["product"].id),
            "line2_quantity": "4",
            "line2_unit_price": "64",
            "line2_pricing_unit": "piece",
        },
    )
    assert order_form.is_valid(), order_form.errors
    assert len(order_form.payload()["lines"]) == 2
    invalid = CommandForm(
        "packaging.create",
        member,
        data={
            **shared,
            "product_id": str(web_data["product"].id),
            "pieces_per_box": "4",
            "area_basis": "declared",
        },
    )
    assert not invalid.is_valid()
    assert "area_per_piece" in invalid.errors
