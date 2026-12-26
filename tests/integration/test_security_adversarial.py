"""复现并防御命令解析与授权竞态攻击。"""

import json
from datetime import date
from uuid import uuid4

import pytest
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.test import Client

from apps.catalog.models import Product
from apps.core import commands
from apps.core.commands import execute_command
from apps.core.contracts import BusinessError, parse_decimal
from apps.core.models import AuditEvent, CommandReceipt, Membership, Store
from apps.finance.models import CashAccount, MoneyEvent
from apps.sales.models import Customer

pytestmark = [pytest.mark.integration, pytest.mark.django_db]
DAY = date(2026, 10, 22)


@pytest.fixture
def security_env() -> dict:
    """只建隔离虚构门店和账号，真实HTTP与命令链共用同一输入。"""
    owner = get_user_model().objects.create_user(username="adversarial-owner")
    other = get_user_model().objects.create_user(username="adversarial-other-owner")
    store = Store.objects.create(name="安全反例虚构店", is_demo=True)
    member = Membership.objects.create(store=store, user=owner, role="owner")
    Membership.objects.create(store=store, user=other, role="owner")
    client = Client()
    client.force_login(owner)
    session = client.session
    session["store_id"] = str(store.id)
    session.save()
    return {"owner": owner, "other": other, "store": store, "member": member, "client": client}


def envelope(data: dict, payload: dict, command_id: str | None = None) -> dict:
    """构造服务端接受的动作信封，不绕开命令权限和事务入口。"""
    return {
        "store_id": str(data["store"].id),
        "command_id": command_id or str(uuid4()),
        "business_date": DAY.isoformat(),
        "payload": payload,
    }


def business_snapshot() -> dict:
    """恶意输入失败前后比对业务、资金、回执和审计，不包含预期会变更的会话。"""
    return {
        model.__name__: list(model.objects.order_by("pk").values())
        for model in (Product, Customer, CashAccount, MoneyEvent, CommandReceipt, AuditEvent)
    }


@pytest.mark.parametrize(
    "name", ["\ud800", "\x00", "超" * 2000], ids=["surrogate", "nul", "overlong"]
)
def test_hostile_text_is_rejected_without_server_error(security_env: dict, name: str) -> None:
    """非法Unicode、NUL和超数据库字段长度不得制造500或残留半单。"""
    before = business_snapshot()
    response = security_env["client"].post(
        "/api/commands/customer.create/",
        json.dumps(envelope(security_env, {"name": name})),
        content_type="application/json",
    )
    assert response.status_code == 422
    assert response.json()["status"] == "rejected"
    assert business_snapshot() == before


def test_deep_json_is_rejected_without_server_error(security_env: dict) -> None:
    """小于请求大小上限的深嵌套JSON也不能触发未捕获递归异常。"""
    body = '{"payload":' + "[" * 12000 + "0" + "]" * 12000 + "}"
    before = business_snapshot()
    response = security_env["client"].post(
        "/api/commands/customer.create/", body, content_type="application/json"
    )
    assert response.status_code == 422
    assert business_snapshot() == before


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_nonfinite_json_literals_are_rejected(security_env: dict, token: str) -> None:
    """JSON标准外的非有限数不能被当作客户姓名写入账本。"""
    body = json.dumps(envelope(security_env, {"name": "PLACEHOLDER"})).replace(
        '"PLACEHOLDER"', token
    )
    before = business_snapshot()
    response = security_env["client"].post(
        "/api/commands/customer.create/", body, content_type="application/json"
    )
    assert response.status_code == 422
    assert business_snapshot() == before


@pytest.mark.parametrize("value", ["1E999999999", "-1E999999999"])
def test_decimal_extreme_exponent_is_a_validation_error(value: str) -> None:
    """极端科学计数法只应被边界拒绝，不应在绝对值运算中溢出。"""
    with pytest.raises(BusinessError):
        parse_decimal(value)


def test_foreign_actor_cannot_replay_or_read_receipt(security_env: dict) -> None:
    """另一同店店主即使知道动作ID，也不能重放或读取别人的回执。"""
    data = security_env
    key = uuid4()
    payload = {"name": "虚构私有现金", "opening_balance": "16000"}
    execute_command(data["owner"], data["store"].id, "cash-account.create", key, DAY, payload)
    before = business_snapshot()
    with pytest.raises(BusinessError) as error:
        execute_command(data["other"], data["store"].id, "cash-account.create", key, DAY, payload)
    assert error.value.status == 403
    data["client"].force_login(data["other"])
    response = data["client"].get(
        f"/api/command-results/{key}/", {"store_id": str(data["store"].id)}
    )
    assert response.status_code == 404
    assert b"16000" not in response.content
    assert business_snapshot() == before


@pytest.mark.parametrize("change", ["role", "membership_active", "user_active"])
def test_revocation_between_initial_check_and_command_is_effective(
    security_env: dict, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """在首次查权限后模拟降权/停用，过账前须重新核验，不使用陈旧角色。"""
    data = security_env
    registry = commands.command_registry()

    def revoke_then_registry() -> dict:
        if change == "role":
            Membership.objects.filter(pk=data["member"].pk).update(role="sales")
        elif change == "membership_active":
            Membership.objects.filter(pk=data["member"].pk).update(is_active=False)
        else:
            get_user_model().objects.filter(pk=data["owner"].pk).update(is_active=False)
        return registry

    monkeypatch.setattr(commands, "command_registry", revoke_then_registry)
    before = business_snapshot()
    with pytest.raises(BusinessError) as error:
        execute_command(
            data["owner"],
            data["store"].id,
            "product.create",
            uuid4(),
            DAY,
            {"name": "不应创建", "sku": "REVOKED"},
        )
    assert error.value.status in {401, 403}
    assert business_snapshot() == before


def test_replay_rechecks_role_after_initial_membership_read(
    security_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回放也须重新检查刚被撤销的财务权限，不能泄露已保存的余额。"""
    data = security_env
    key = uuid4()
    payload = {"name": "虚构财务账户", "opening_balance": "16000"}
    execute_command(data["owner"], data["store"].id, "cash-account.create", key, DAY, payload)
    registry = commands.command_registry()

    def downgrade_then_registry() -> dict:
        Membership.objects.filter(pk=data["member"].pk).update(role="sales")
        return registry

    monkeypatch.setattr(commands, "command_registry", downgrade_then_registry)
    before = business_snapshot()
    with pytest.raises(BusinessError) as error:
        execute_command(data["owner"], data["store"].id, "cash-account.create", key, DAY, payload)
    assert error.value.status == 403
    assert business_snapshot() == before


def test_store_rules_are_rechecked_under_ledger_lock(
    security_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """演示标记被撤销后，不得借初次读取的旧状态写入未确认店规的正式店。"""
    data = security_env
    registry = commands.command_registry()

    def change_store_then_registry() -> dict:
        Store.objects.filter(pk=data["store"].pk).update(is_demo=False, settings={})
        return registry

    monkeypatch.setattr(commands, "command_registry", change_store_then_registry)
    before = business_snapshot()
    with pytest.raises(BusinessError) as error:
        execute_command(
            data["owner"],
            data["store"].id,
            "product.create",
            uuid4(),
            DAY,
            {"name": "不应创建", "sku": "FORMAL-UNCONFIRMED"},
        )
    assert error.value.code == "rules_unconfirmed"
    assert business_snapshot() == before


def test_inactive_user_cannot_use_stale_user_instance(security_env: dict) -> None:
    """旧User实例的is_active缓存不得覆盖数据库中的停用状态。"""
    data = security_env
    get_user_model().objects.filter(pk=data["owner"].pk).update(is_active=False)
    before = business_snapshot()
    with pytest.raises(BusinessError):
        execute_command(
            data["owner"],
            data["store"].id,
            "product.create",
            uuid4(),
            DAY,
            {"name": "不应创建", "sku": "INACTIVE"},
        )
    assert business_snapshot() == before


def test_csrf_and_store_scope_remain_enforced(security_env: dict) -> None:
    """有会话也不能无CSRF写入；合法CSRF也不能指定未授权门店。"""
    data = security_env
    client = Client(enforce_csrf_checks=True)
    client.force_login(data["owner"])
    before = business_snapshot()
    body = envelope(data, {"name": "不应创建"})
    assert (
        client.post(
            "/api/commands/customer.create/", body, content_type="application/json"
        ).status_code
        == 403
    )
    client.get("/login/")
    token = client.cookies[django_settings.CSRF_COOKIE_NAME].value
    body["store_id"] = str(Store.objects.create(name="其他虚构店").id)
    response = client.post(
        "/api/commands/customer.create/",
        body,
        content_type="application/json",
        HTTP_X_CSRFTOKEN=token,
    )
    assert response.status_code == 403
    assert business_snapshot() == before
