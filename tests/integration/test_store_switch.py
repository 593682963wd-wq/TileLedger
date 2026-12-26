"""验证双店切换、旧表单与回执范围。"""

from datetime import date
from typing import Any
from uuid import uuid4

import pytest
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from apps.core.commands import execute_command
from apps.core.models import AuditEvent, CommandReceipt, Membership, Store
from apps.sales.models import Customer
from apps.web.forms import CommandForm

pytestmark = [pytest.mark.integration, pytest.mark.django_db]
DAY = date(2026, 10, 22)


@pytest.fixture
def two_stores(settings: Any) -> dict:
    """独立创建两本虚构账及单店/双店身份，不依赖本机演示数据。"""
    settings.DEMO_AUTO_LOGIN = False
    owner = get_user_model().objects.create_user(username="two-stores-owner")
    single = get_user_model().objects.create_user(username="one-store-owner")
    mixed = get_user_model().objects.create_user(username="different-store-roles")
    stores = [Store.objects.create(name=f"虚构门店{label}") for label in ("A", "B")]
    for store in stores:
        Membership.objects.create(store=store, user=owner, role="owner")
    Membership.objects.create(store=stores[0], user=single, role="owner")
    Membership.objects.create(store=stores[0], user=mixed, role="sales")
    Membership.objects.create(store=stores[1], user=mixed, role="owner")
    rows = []
    for store, label in zip(stores, ("A", "B"), strict=True):

        def run(action: str, **payload: Any) -> dict:
            return execute_command(owner, store.id, action, uuid4(), DAY, payload)["result"]

        product = run("product.create", name=f"PRIVATE-PRODUCT-{label}", sku=f"SKU-{label}")
        customer = run("customer.create", name=f"PRIVATE-CUSTOMER-{label}")
        order = run(
            "order.create",
            customer_id=customer["id"],
            product_id=product["id"],
            quantity="2",
            unit_price="12",
        )
        account = run("cash-account.create", name=f"PRIVATE-CASH-{label}", channel="cash")
        rows.append({"product": product, "customer": customer, "order": order, "account": account})
    return {
        "owner": owner,
        "single": single,
        "mixed": mixed,
        "a": stores[0],
        "b": stores[1],
        "rows": rows,
    }


def client_for(data: dict, identity: str = "owner", *, csrf: bool = False) -> Client:
    """固定当前A店，避免测试依赖UUID或默认排序。"""
    client = Client(enforce_csrf_checks=csrf)
    client.force_login(data[identity])
    session = client.session
    session["store_id"] = str(data["a"].id)
    session.save()
    return client


def customer_form(store: Store | None, **overrides: Any) -> dict:
    """构造无引用对象的创建表单，覆盖最容易静默串店的动作。"""
    values = {
        "command_id": str(uuid4()),
        "business_date": DAY.isoformat(),
        "name": "旧标签页客户",
        "phone": "",
    }
    if store is not None:
        values["origin_store_id"] = str(store.id)
    return {**values, **overrides}


@pytest.mark.parametrize(
    "path,private_word",
    [
        ("/catalog/", "PRIVATE-PRODUCT"),
        ("/orders/", "PRIVATE-CUSTOMER"),
        ("/finance/", "PRIVATE-CASH"),
    ],
)
def test_switch_changes_visible_ledger(two_stores: dict, path: str, private_word: str) -> None:
    """同一老板切店后目录、客户订单和资金页面只显示目标账本。"""
    client = client_for(two_stores)
    first = client.get(path)
    assert first.status_code == 200
    assert f"{private_word}-A" in first.content.decode()
    assert f"{private_word}-B" not in first.content.decode()
    choices = first.context["store_choices"]
    assert {row["id"] for row in choices} == {str(two_stores[key].id) for key in ("a", "b")}
    response = client.post(
        reverse("store-switch"),
        {"store_id": str(two_stores["b"].id), "next": "https://redirect.invalid/"},
    )
    assert response.status_code == 302 and response.url == reverse("dashboard")
    second = client.get(path)
    assert second.context["current_store_id"] == str(two_stores["b"].id)
    assert f"{private_word}-B" in second.content.decode()
    assert f"{private_word}-A" not in second.content.decode()


def test_switch_requires_post_and_csrf(two_stores: dict) -> None:
    """切店属于状态变更，第三方链接或无令牌表单不能改当前账本。"""
    client = client_for(two_stores, csrf=True)
    target = {"store_id": str(two_stores["b"].id)}
    assert client.get(reverse("store-switch"), target).status_code == 405
    assert client.post(reverse("store-switch"), target).status_code == 403
    assert client.session["store_id"] == str(two_stores["a"].id)
    client.get("/")
    token = client.cookies[django_settings.CSRF_COOKIE_NAME].value
    response = client.post(reverse("store-switch"), target, HTTP_X_CSRFTOKEN=token)
    assert response.status_code == 302
    assert client.session["store_id"] == str(two_stores["b"].id)


@pytest.mark.parametrize("target_kind", ["unauthorized", "inactive", "malformed", "missing"])
def test_switch_rejects_invalid_membership(two_stores: dict, target_kind: str) -> None:
    """知道店ID也不构成权限，拒绝时不能泄露店名或改变当前选择。"""
    client = client_for(two_stores)
    hidden_name = "未授权门店-PRIVATE-NAME"
    if target_kind == "unauthorized":
        target = str(Store.objects.create(name=hidden_name).id)
    elif target_kind == "inactive":
        Membership.objects.filter(store=two_stores["b"], user=two_stores["owner"]).update(
            is_active=False
        )
        target = str(two_stores["b"].id)
    else:
        target = "invalid-uuid" if target_kind == "malformed" else ""
    response = client.post(reverse("store-switch"), {"store_id": target})
    assert response.status_code == 403
    assert hidden_name not in response.content.decode()
    assert client.session["store_id"] == str(two_stores["a"].id)


def test_switch_requires_active_user(two_stores: dict) -> None:
    """账号停用后不能借仍在浏览器中的会话切换门店。"""
    client = client_for(two_stores)
    get_user_model().objects.filter(pk=two_stores["owner"].pk).update(is_active=False)
    assert (
        client.post(reverse("store-switch"), {"store_id": str(two_stores["b"].id)}).status_code
        == 401
    )


def test_old_form_rejects_after_switch_and_preserves_original_lookup(two_stores: dict) -> None:
    """A店旧表单在B店提交必须明确冲突，不新增客户、回执或审计。"""
    client = client_for(two_stores)
    opened = client.get("/commands/customer.create/")
    form = opened.context["command_form"]
    assert str(form["origin_store_id"].value()) == str(two_stores["a"].id)
    payload = customer_form(two_stores["a"], command_id=str(form["command_id"].value()))
    before = (Customer.objects.count(), CommandReceipt.objects.count(), AuditEvent.objects.count())
    client.post(reverse("store-switch"), {"store_id": str(two_stores["b"].id)})
    rejected = client.post("/commands/customer.create/", payload)
    assert rejected.status_code == 409
    assert "门店已切换" in rejected.content.decode()
    assert rejected.context["receipt"] is None
    assert rejected.context["command_form"].data["name"] == payload["name"]
    assert f"store_id={two_stores['a'].id}" in rejected.context["command_form"].lookup_url
    assert before == (
        Customer.objects.count(),
        CommandReceipt.objects.count(),
        AuditEvent.objects.count(),
    )


@pytest.mark.parametrize("deactivate_other", [False, True])
def test_multi_store_form_requires_original_store(two_stores: dict, deactivate_other: bool) -> None:
    """移除另一店的活动权限也不允许缺少原店的历史表单改投当前店。"""
    client = client_for(two_stores)
    if deactivate_other:
        Membership.objects.filter(store=two_stores["b"], user=two_stores["owner"]).update(
            is_active=False
        )
    response = client.post("/commands/customer.create/", customer_form(None))
    assert response.status_code == 409
    assert not Customer.objects.filter(name="旧标签页客户").exists()


@pytest.mark.parametrize("invalid_current", ["revoked", "malformed", "missing"])
def test_write_does_not_fallback_to_another_store(two_stores: dict, invalid_current: str) -> None:
    """旧店撤权、损坏或缺失会话门店时，POST不选择另一个有权门店。"""
    client = client_for(two_stores)
    if invalid_current == "revoked":
        Membership.objects.filter(store=two_stores["a"], user=two_stores["owner"]).update(
            is_active=False
        )
    else:
        session = client.session
        if invalid_current == "missing":
            session.pop("store_id")
        else:
            session["store_id"] = "invalid-uuid"
        session.save()
    response = client.post("/commands/customer.create/", customer_form(two_stores["a"]))
    assert response.status_code == 403
    assert not Customer.objects.filter(name="旧标签页客户").exists()


def test_form_origin_is_server_selected_and_not_business_payload(two_stores: dict) -> None:
    """GET伪造原店无效；提交元数据不能进入核心命令字段合同。"""
    client = client_for(two_stores)
    response = client.get(
        "/commands/customer.create/", {"origin_store_id": str(two_stores["b"].id)}
    )
    assert str(response.context["command_form"]["origin_store_id"].value()) == str(
        two_stores["a"].id
    )
    member = Membership.objects.get(store=two_stores["a"], user=two_stores["owner"])
    form = CommandForm("customer.create", member, data=customer_form(two_stores["a"]))
    assert form.is_valid(), form.errors
    assert "origin_store_id" not in form.payload()
    saved = client.post("/commands/customer.create/", customer_form(two_stores["a"]))
    assert saved.context["receipt"] is not None
    assert Customer.objects.get(name="旧标签页客户").store_id == two_stores["a"].id


def test_role_is_recomputed_per_store(two_stores: dict) -> None:
    """同一账号在A店销售、B店店主，不能把B店财务权限带回A店。"""
    client = client_for(two_stores, "mixed")
    assert client.get("/finance/").status_code == 403
    assert client.get(f"/orders/{two_stores['rows'][0]['order']['order_id']}/").status_code == 404
    client.post(reverse("store-switch"), {"store_id": str(two_stores["b"].id)})
    assert client.get("/finance/").status_code == 200
    assert client.get("/").context["role_label"] == "店主"
    client.post(reverse("store-switch"), {"store_id": str(two_stores["a"].id)})
    assert client.get("/finance/").status_code == 403
    assert client.get("/").context["role_label"] == "销售"


def test_cross_store_object_ids_remain_rejected(two_stores: dict) -> None:
    """有权访问两店也不能把B店商品对象用于A店命令。"""
    client = client_for(two_stores)
    b_row = two_stores["rows"][1]
    assert client.get(f"/orders/{b_row['order']['order_id']}/").status_code == 404
    response = client.post(
        "/api/commands/price.set/",
        {
            "store_id": str(two_stores["a"].id),
            "command_id": str(uuid4()),
            "business_date": DAY.isoformat(),
            "payload": {"product_id": b_row["product"]["id"], "unit": "piece", "unit_price": "1"},
        },
        content_type="application/json",
    )
    assert response.status_code == 404


def test_receipt_other_store_prompts_switch_without_result(two_stores: dict) -> None:
    """查原店回执先验证权限再提示切回，不能在B店直接显示A店结果。"""
    client = client_for(two_stores)
    payload = customer_form(two_stores["a"])
    client.post("/commands/customer.create/", payload)
    path = reverse("receipt-lookup", args=[payload["command_id"]])
    client.post(reverse("store-switch"), {"store_id": str(two_stores["b"].id)})
    response = client.get(path, {"store_id": str(two_stores["a"].id)})
    assert response.status_code == 200
    assert response.context["receipt_store_switch"] == {
        "id": str(two_stores["a"].id),
        "name": two_stores["a"].name,
        "command_id": payload["command_id"],
    }
    assert "receipt" not in response.context
    before = (Customer.objects.count(), CommandReceipt.objects.count(), AuditEvent.objects.count())
    switched = client.post(
        reverse("store-switch"),
        {
            "store_id": str(two_stores["a"].id),
            "command_id": payload["command_id"],
            "next": "https://redirect.invalid/",
        },
        follow=True,
    )
    assert switched.redirect_chain == [(f"{path}?store_id={two_stores['a'].id}", 302)]
    assert switched.context["receipt"] is not None
    assert before == (
        Customer.objects.count(),
        CommandReceipt.objects.count(),
        AuditEvent.objects.count(),
    )
    client.post(reverse("store-switch"), {"store_id": str(two_stores["b"].id)})
    Membership.objects.filter(store=two_stores["a"], user=two_stores["owner"]).update(
        is_active=False
    )
    forbidden = client.get(path, {"store_id": str(two_stores["a"].id)})
    assert forbidden.status_code == 403
    assert two_stores["a"].name not in forbidden.content.decode()
    assert "旧标签页客户" not in forbidden.content.decode()


@pytest.mark.parametrize("deactivate_other", [False, True])
def test_multi_store_api_requires_explicit_target(two_stores: dict, deactivate_other: bool) -> None:
    """多店及历史多店请求缺少目标必须拒绝，显式目标仍按有效权限执行。"""
    client = client_for(two_stores)
    if deactivate_other:
        Membership.objects.filter(store=two_stores["b"], user=two_stores["owner"]).update(
            is_active=False
        )
    body = {
        "command_id": str(uuid4()),
        "business_date": DAY.isoformat(),
        "payload": {"name": "API新客户"},
    }
    rejected = client.post("/api/commands/customer.create/", body, content_type="application/json")
    assert rejected.status_code == 422 and rejected.json()["error_code"] == "store_required"
    assert not Customer.objects.filter(name="API新客户").exists()
    body["store_id"] = str(two_stores["a"].id)
    accepted = client.post("/api/commands/customer.create/", body, content_type="application/json")
    assert accepted.status_code == 200
    assert Customer.objects.get(name="API新客户").store_id == two_stores["a"].id


def test_single_store_legacy_form_and_api_remain_compatible(two_stores: dict) -> None:
    """唯一历史门店的客户端可省略门店字段，既有演示表单和接口保持可用。"""
    client = Client()
    client.force_login(two_stores["single"])
    saved = client.post("/commands/customer.create/", customer_form(None))
    assert saved.status_code == 200 and saved.context["receipt"] is not None
    response = client.post(
        "/api/commands/customer.create/",
        {
            "command_id": str(uuid4()),
            "business_date": DAY.isoformat(),
            "payload": {"name": "单店API客户"},
        },
        content_type="application/json",
    )
    assert response.status_code == 200
    assert Customer.objects.get(name="单店API客户").store_id == two_stores["a"].id


def test_read_same_store_does_not_rewrite_session(two_stores: dict) -> None:
    """旧页面GET不无条件保存会话，避免并发切店被旧读取响应覆盖。"""
    client = client_for(two_stores)
    response = client.get("/catalog/")
    assert response.status_code == 200
    assert not response.wsgi_request.session.modified


@pytest.mark.parametrize("change", ["revoke", "change_role"])
def test_membership_change_during_write_cannot_use_old_authority(
    two_stores: dict,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    """模拟表单核验后、事务取锁前撤权，不能沿用旧关系或改投B店。"""
    from apps.core import commands

    original = commands.get_membership
    checked_without_lock = False

    def change_before_lock(user: Any, store_id: Any, *, lock: bool = False) -> Membership:
        nonlocal checked_without_lock
        member = original(user, store_id, lock=lock)
        if not lock and not checked_without_lock:
            checked_without_lock = True
            changed = {"is_active": False} if change == "revoke" else {"role": "driver"}
            Membership.objects.filter(pk=member.pk).update(**changed)
        return member

    monkeypatch.setattr(commands, "get_membership", change_before_lock)
    client = client_for(two_stores)
    before = (Customer.objects.count(), CommandReceipt.objects.count(), AuditEvent.objects.count())
    response = client.post("/commands/customer.create/", customer_form(two_stores["a"]))
    assert checked_without_lock
    assert response.context["receipt"] is None
    assert response.context["command_form"].non_field_errors()
    assert before == (
        Customer.objects.count(),
        CommandReceipt.objects.count(),
        AuditEvent.objects.count(),
    )
    assert client.session["store_id"] == str(two_stores["a"].id)


@pytest.mark.parametrize(
    "invalid_receipt",
    [
        "malformed",
        "empty",
        "unknown",
        "other_actor",
        "other_store",
        "incomplete",
        "role_changed",
    ],
)
def test_receipt_switch_requires_valid_owned_target(two_stores: dict, invalid_receipt: str) -> None:
    """回执跳转只认目标店本人已完成动作；无效编号和换权不能先切走当前店。"""
    client = client_for(two_stores)
    payload = customer_form(two_stores["a"])
    client.post("/commands/customer.create/", payload)
    record = CommandReceipt.objects.get(command_id=payload["command_id"])
    command_id = payload["command_id"]
    if invalid_receipt == "malformed":
        command_id = "https://redirect.invalid/"
    elif invalid_receipt == "empty":
        command_id = ""
    elif invalid_receipt == "unknown":
        command_id = str(uuid4())
    elif invalid_receipt == "other_actor":
        CommandReceipt.objects.filter(pk=record.pk).update(actor=two_stores["single"])
    elif invalid_receipt == "other_store":
        CommandReceipt.objects.filter(pk=record.pk).update(store=two_stores["b"])
    elif invalid_receipt == "incomplete":
        CommandReceipt.objects.filter(pk=record.pk).update(is_complete=False)
    else:
        Membership.objects.filter(user=two_stores["owner"], store=two_stores["a"]).update(
            role="driver"
        )
    client.post(reverse("store-switch"), {"store_id": str(two_stores["b"].id)})
    response = client.post(
        reverse("store-switch"),
        {
            "store_id": str(two_stores["a"].id),
            "command_id": command_id,
            "next": "https://redirect.invalid/",
        },
    )
    assert response.status_code == (422 if invalid_receipt in {"malformed", "empty"} else 403)
    assert client.session["store_id"] == str(two_stores["b"].id)
    assert "旧标签页客户" not in response.content.decode()


@pytest.fixture
def demo_with_extra_store(settings: Any) -> dict:
    """构造固定双店加未初始化第三店，专测自动身份目标不可扩大。"""
    from apps.core.demo import DEMO_SEED_VERSIONS

    settings.APP_ENV = "demo"
    settings.DEMO_AUTO_LOGIN = True
    owner = get_user_model().objects.create_user(username="demo-owner")
    seeded = []
    for index, (store_id, version) in enumerate(DEMO_SEED_VERSIONS.items(), start=1):
        store = Store.objects.create(
            id=store_id, name=f"固定虚构{index}店", settings={"seed_version": version}
        )
        Membership.objects.create(store=store, user=owner, role="owner")
        seeded.append(store)
    extra = Store.objects.create(name="PRIVATE-未初始化第三店")
    Membership.objects.create(store=extra, user=owner, role="owner")
    command_id = uuid4()
    execute_command(
        owner, extra.pk, "customer.create", command_id, DAY, {"name": "PRIVATE-第三店客户"}
    )
    return {"owner": owner, "seeded": seeded, "extra": extra, "receipt": command_id}


def test_auto_demo_blocks_extra_store_in_every_target_entry(demo_with_extra_store: dict) -> None:
    """有效CSRF自动身份不能绕过菜单白名单写第三店或通过任一回执入口读取。"""
    data = demo_with_extra_store
    client = Client(enforce_csrf_checks=True)
    entered = client.get("/")
    assert entered.status_code == 200 and entered.context["demo_auto_login"] is True
    assert {row["id"] for row in entered.context["store_choices"]} == {
        str(store.pk) for store in data["seeded"]
    }
    token = client.cookies[django_settings.CSRF_COOKIE_NAME].value
    target = str(data["extra"].pk)
    initial_store = client.session["store_id"]
    before = (Customer.objects.count(), CommandReceipt.objects.count(), AuditEvent.objects.count())
    blocked = [
        client.post(reverse("store-switch"), {"store_id": target}, HTTP_X_CSRFTOKEN=token),
        client.post(
            "/api/commands/customer.create/",
            {
                "store_id": target,
                "command_id": str(uuid4()),
                "business_date": DAY.isoformat(),
                "payload": {"name": "不得创建"},
            },
            content_type="application/json",
            HTTP_X_CSRFTOKEN=token,
        ),
        client.get(reverse("command-result", args=[data["receipt"]]), {"store_id": target}),
        client.get(reverse("receipt-lookup", args=[data["receipt"]]), {"store_id": target}),
        client.post(
            reverse("store-switch"),
            {
                "store_id": target,
                "command_id": str(data["receipt"]),
            },
            HTTP_X_CSRFTOKEN=token,
        ),
    ]
    for response in blocked:
        assert response.status_code == 403
        assert "PRIVATE-" not in response.content.decode()
    assert before == (
        Customer.objects.count(),
        CommandReceipt.objects.count(),
        AuditEvent.objects.count(),
    )
    assert client.session["store_id"] == initial_store
    second = data["seeded"][1]
    allowed = client.post(
        "/api/commands/customer.create/",
        {
            "store_id": str(second.pk),
            "command_id": str(uuid4()),
            "business_date": DAY.isoformat(),
            "payload": {"name": "允许的二店客户"},
        },
        content_type="application/json",
        HTTP_X_CSRFTOKEN=token,
    )
    assert allowed.status_code == 200
    assert Customer.objects.get(name="允许的二店客户").store_id == second.pk


def test_manual_session_keeps_authorized_extra_store_access(demo_with_extra_store: dict) -> None:
    """手动身份正常使用其授权第三店，自动体验限制不能误封正式登录。"""
    data = demo_with_extra_store
    client = Client()
    client.force_login(data["owner"])
    target = str(data["extra"].pk)
    assert client.post(reverse("store-switch"), {"store_id": target}).status_code == 302
    assert client.get("/").context["demo_auto_login"] is False
    response = client.post(
        "/api/commands/customer.create/",
        {
            "store_id": target,
            "command_id": str(uuid4()),
            "business_date": DAY.isoformat(),
            "payload": {"name": "手动登录的第三店客户"},
        },
        content_type="application/json",
    )
    assert response.status_code == 200
    assert (
        client.get(
            reverse("command-result", args=[data["receipt"]]), {"store_id": target}
        ).status_code
        == 200
    )
    assert (
        client.get(reverse("receipt-lookup", args=[data["receipt"]]), {"store_id": target}).context[
            "receipt"
        ]
        is not None
    )
