"""验证白话表单文案不改变业务字段与金额含义。"""

import uuid
from collections.abc import Iterable
from typing import Any, cast

import pytest
from django import forms
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from apps.catalog.models import Product
from apps.core.models import Membership, Store
from apps.delivery.models import Delivery, ReturnRecord
from apps.finance.models import ExpenseSource
from apps.purchasing.models import PurchaseOrder, Receipt, Supplier
from apps.sales.models import Customer, SalesOrder, SalesOrderLine
from apps.web.copy import ACTION_HELP, FIELD_HELP
from apps.web.forms import CHOICES, DEFAULTS, SPECS, CommandForm
from apps.workforce.models import PayrollPool, Worker

pytestmark = [pytest.mark.django_db, pytest.mark.integration]

# 改文案前的字段/选项值/默认值快照；显示文字可优化，业务合同不能随之漂移。
EXPECTED_CONTRACT = {
    "fields": {
        "product.create": "name sku base_unit quantity_step",
        "packaging.create": "product_id pieces_per_box area_per_piece? area_basis length_mm? "
        "width_mm?",
        "price.set": "product_id unit unit_price",
        "warehouse.create": "name",
        "supplier.create": "name",
        "purchase.create": "supplier_id product_id quantity goods_amount",
        "purchase.receive": "purchase_id warehouse_id quantity batch_code color_code grade "
        "goods_amount freight_estimate unloading_amount",
        "purchase.adjust-cost": "receipt_id actual_freight expected_version?",
        "customer.create": "name phone?",
        "order.create": "customer_id product_id quantity unit_price pricing_unit demand_area? "
        "service_amount discount",
        "inventory.reserve": "line_id warehouse_id batch_id quantity expected_version?",
        "order.dispatch": "order_id line_id quantity user_id? expected_version?",
        "delivery.confirm": "delivery_id quantity evidence expected_version?",
        "delivery.damage": "delivery_id quantity reason expected_version?",
        "return.receive": "delivery_id quantity reason expected_version?",
        "return.inspect": "return_id result expected_version?",
        "return.credit": "return_id expected_version?",
        "order.cancel": "order_id reason expected_version?",
        "cash-account.create": "name channel opening_balance",
        "payment.receive": "order_id account_id amount evidence",
        "payment.refund": "order_id account_id amount evidence reason",
        "payment.transfer": "from_account_id to_account_id amount evidence",
        "expense.create": "source_key category amount? status description advanced_by?",
        "expense.allocate": "expense_id order_id basis method",
        "expense.pay": "expense_id account_id amount evidence",
        "worker.create": "name pay_type piece_policy user_id?",
        "payroll.create": "worker_id source_key month amount kind",
        "payroll.allocate": "payroll_id order_id amount service_date",
        "payroll.pay": "payroll_id account_id amount evidence",
        "work.report": "work_order_id actual_quantity actual_unit evidence expected_version?",
        "expense.confirm": "expense_id amount expected_version?",
        "supplier.pay": "purchase_id account_id amount evidence",
        "inventory.transfer": "position_id destination_id quantity expected_version?",
        "inventory.receive-transfer": "transfer_id quantity result expected_version?",
        "period.review": "payroll_complete expenses_complete cash_complete reason",
        "period.close": "reason",
        "trip.create": "driver_id vehicle_type reference order_ids notes?",
    },
    "choices": {
        "payroll_complete": ["false", "true"],
        "expenses_complete": ["false", "true"],
        "cash_complete": ["false", "true"],
        "base_unit": ["片", "件", "袋", "公斤"],
        "area_basis": ["declared", "dimensions", "not_applicable"],
        "unit": ["piece", "sqm", "box"],
        "pricing_unit": ["piece", "sqm", "box"],
        "result": ["saleable", "damaged"],
        "channel": ["cash", "bank", "wechat"],
        "category": ["transport", "rent", "fuel", "repair", "other"],
        "status": ["confirmed", "pending"],
        "pay_type": ["monthly", "piece", "hourly", "family_estimate"],
        "piece_policy": ["included", "additional", "unknown"],
        "kind": ["fixed", "additional", "estimate"],
        "vehicle_type": ["unknown", "owned", "contractor", "driver_owned"],
        "method": ["weight", "manual", "hours"],
    },
    "defaults": {
        "payroll_complete": "false",
        "expenses_complete": "false",
        "cash_complete": "false",
        "base_unit": "片",
        "quantity_step": "1",
        "area_basis": "declared",
        "unit": "piece",
        "pricing_unit": "piece",
        "grade": "优等",
        "freight_estimate": "0",
        "unloading_amount": "0",
        "service_amount": "0",
        "discount": "0",
        "opening_balance": "0",
        "status": "confirmed",
        "vehicle_type": "unknown",
        "piece_policy": "unknown",
        "kind": "fixed",
        "pay_type": "monthly",
    },
}


@pytest.fixture
def plain_member(settings: Any) -> Membership:
    """建立单岗位虚构身份，仅操作独立测试数据库。"""
    settings.DEMO_AUTO_LOGIN = False
    store = Store.objects.create(name="白话表单虚构店", is_demo=True)
    user = get_user_model().objects.create_user(username="plain-owner")
    member = Membership.objects.create(store=store, user=user, role="owner")
    Customer.objects.create(store=store, name="白话模拟客户", created_by=user)
    for index in (1, 2, 3):
        Product.objects.create(store=store, name=f"白话商品{index}", sku=f"PLAIN-{index}")
    return member


def test_display_changes_keep_command_contract(plain_member: Membership) -> None:
    """完整保留命令字段串、实际选项值和默认数据，新增提示覆盖所有已有动作。"""
    assert {action: spec[1] for action, spec in SPECS.items()} == EXPECTED_CONTRACT["fields"]
    assert {
        name: [choice[0] for choice in choices] for name, choices in CHOICES.items()
    } == EXPECTED_CONTRACT["choices"]
    assert DEFAULTS == EXPECTED_CONTRACT["defaults"]
    assert set(ACTION_HELP) == set(SPECS)
    for action, (_, tokens) in SPECS.items():
        form = CommandForm(action, plain_member)
        expected = {"command_id", "business_date", "origin_store_id"} | {
            token.rstrip("?") for token in tokens.split()
        }
        if action == "order.create":
            expected |= {
                f"line{index}_{key}"
                for index in (2, 3)
                for key in ("product_id", "quantity", "unit_price", "pricing_unit")
            }
        if action == "expense.allocate":
            expected |= {"second_order_id", "second_basis"}
        assert set(form.fields) == expected, action
        assert all(
            word not in ACTION_HELP[action] for word in ("JSON", "来源池", "贷项", "对象版本")
        )
        assert all(
            word not in str(field.help_text)
            for field in form.fields.values()
            for word in ("JSON", "来源池", "贷项", "对象版本")
        )


def test_plain_money_and_quantity_meanings(plain_member: Membership) -> None:
    """数量步长不是起购量，费用、工资、退款和金额分配不能混成付款。"""
    product = CommandForm("product.create", plain_member)
    assert product.fields["base_unit"].label == "按什么数货"
    assert "不是最少购买数量" in product.fields["quantity_step"].help_text
    for action, label in (("expense.create", "费用单号"), ("payroll.create", "工资单号")):
        form = CommandForm(action, plain_member)
        assert form.fields["source_key"].label == label
        assert "同一个单号" in form.fields["source_key"].help_text
    assert SPECS["order.create"][0] == "开订单"
    assert SPECS["payroll.create"][0] == "记一笔应付工资"
    assert SPECS["payroll.pay"][0] == "记录已付工资"
    assert "实际付款" in ACTION_HELP["expense.create"]
    assert "不重复增加费用" in ACTION_HELP["expense.allocate"]
    assert "不再增加工资总额" in ACTION_HELP["payroll.allocate"]
    assert "实际退款需另记" in ACTION_HELP["return.credit"]
    assert "确实已经退给客户" in ACTION_HELP["payment.refund"]
    assert "商品计量单位" in dict(CHOICES["pricing_unit"])["piece"]
    assert "发生当天" in FIELD_HELP["business_date"]


def test_three_product_lines_and_dates_keep_payload(plain_member: Membership) -> None:
    """三商品行和原生日期控件继续输出原合同，文案不参与数量或金额计算。"""
    products = list(Product.objects.filter(store=plain_member.store).order_by("sku"))
    customer = Customer.objects.get(store=plain_member.store)
    today = timezone.localdate().isoformat()
    data = {
        "command_id": str(uuid.uuid4()),
        "business_date": today,
        "customer_id": str(customer.pk),
        "service_amount": "0",
        "discount": "0",
    }
    for index, product in enumerate(products, 1):
        prefix = "" if index == 1 else f"line{index}_"
        data.update(
            {
                f"{prefix}product_id": str(product.pk),
                f"{prefix}quantity": "4",
                f"{prefix}unit_price": "64.123456",
                f"{prefix}pricing_unit": "piece",
            }
        )
    form = CommandForm("order.create", plain_member, data=data)
    assert form.is_valid(), form.errors
    assert form.payload() == {
        "customer_id": str(customer.pk),
        "service_amount": "0",
        "discount": "0",
        "lines": [
            {
                "product_id": str(product.pk),
                "quantity": "4",
                "unit_price": "64.123456",
                "pricing_unit": "piece",
            }
            for product in products
        ],
    }
    assert form.fields["business_date"].label == "业务日期"
    assert form.fields["business_date"].widget.input_type == "date"
    assert CommandForm("payroll.create", plain_member).fields["month"].widget.input_type == "date"
    client = Client()
    client.force_login(plain_member.user)
    response = client.get("/commands/order.create/")
    assert response.status_code == 200
    html = response.content.decode()
    for name in (
        "business_date",
        "line2_product_id",
        "line3_product_id",
        "line2_pricing_unit",
        "line3_pricing_unit",
    ):
        assert f'name="{name}"' in html
    assert "第2行" in html and "第3行" in html
    assert "按片/件（商品计量单位）" in html


def test_business_choices_are_identifiable_without_money(plain_member: Membership) -> None:
    """同一门店的费用、工资、退货和采购可辨认，名称不增加金额且不扩大可选范围。"""
    today = timezone.localdate()
    store = plain_member.store
    product = Product.objects.filter(store=store).order_by("sku").first()
    assert product is not None
    customer = Customer.objects.get(store=store)
    supplier = Supplier.objects.create(store=store, name="模拟上游砖厂")
    purchase = PurchaseOrder.objects.create(
        store=store,
        supplier=supplier,
        product=product,
        quantity=40,
        goods_amount="9876543.21",
    )
    receipt = Receipt.objects.create(
        store=store,
        purchase=purchase,
        quantity=40,
        goods_amount="9876543.21",
        business_date=today,
        command_id=uuid.uuid4(),
    )
    expense = ExpenseSource.objects.create(
        store=store,
        source_key="费用-运货01",
        description="展厅送到客户家",
        category="transport",
        amount="9876543.21",
        status="confirmed",
        business_date=today,
        command_id=uuid.uuid4(),
    )
    worker = Worker.objects.create(store=store, name="模拟员工乙")
    payroll = PayrollPool.objects.create(
        store=store,
        worker=worker,
        source_key="工资-01",
        month=today.replace(day=1),
        business_date=today,
        amount="9876543.21",
        kind="fixed",
        command_id=uuid.uuid4(),
    )
    order = SalesOrder.objects.create(
        store=store,
        customer=customer,
        number="可辨认订单-01",
        created_by=plain_member.user,
        total_amount="9876543.21",
        business_date=today,
    )
    line = SalesOrderLine.objects.create(
        store=store,
        order=order,
        product=product,
        quantity=40,
        unit_price=64,
        net_amount="9876543.21",
        pricing_unit="piece",
        pricing_quantity=40,
    )
    delivery = Delivery.objects.create(
        store=store,
        order=order,
        line=line,
        quantity=40,
        business_date=today,
        command_id=uuid.uuid4(),
    )
    returned = ReturnRecord.objects.create(
        store=store,
        delivery=delivery,
        quantity=4,
        amount="9876543.21",
        reason="模拟退货",
        business_date=today,
        command_id=uuid.uuid4(),
    )
    other_store = Store.objects.create(name="不在本人门店")
    hidden = ExpenseSource.objects.create(
        store=other_store,
        source_key="别店费用-SECRET",
        category="other",
        amount=1,
        business_date=today,
        command_id=uuid.uuid4(),
    )
    expected = (
        ("expense.pay", "expense_id", expense, ("费用-运货01", "展厅送到客户家")),
        ("payroll.pay", "payroll_id", payroll, ("工资-01", "模拟员工乙", f"{today:%Y年%m月}")),
        ("return.credit", "return_id", returned, ("可辨认订单-01", "退货4片")),
        (
            "purchase.adjust-cost",
            "receipt_id",
            receipt,
            ("模拟上游砖厂", "白话商品1", today.isoformat()),
        ),
        ("purchase.receive", "purchase_id", purchase, ("模拟上游砖厂", "白话商品1", "采购")),
    )
    for action, field_name, obj, identifying_text in expected:
        form = CommandForm(action, plain_member)
        choices = dict(
            cast(
                Iterable[tuple[str, str]], cast(forms.ChoiceField, form.fields[field_name]).choices
            )
        )
        label = choices[str(obj.pk)]
        assert all(text in label for text in identifying_text), label
        assert "9876543" not in label and "¥" not in label, label
        assert not label.startswith("记录 "), label
        assert str(hidden.pk) not in choices
    assert dict(CHOICES["result"]) == {"saleable": "完好，可以再卖", "damaged": "破损，不能再卖"}
    transfer_form = CommandForm("inventory.receive-transfer", plain_member)
    assert (
        dict(
            cast(
                Iterable[tuple[str, str]],
                cast(forms.ChoiceField, transfer_form.fields["result"]).choices,
            )
        )["inspection"]
        == "先检查再卖"
    )
