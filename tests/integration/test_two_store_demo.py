"""双店虚构初始化、原账保护和免登录白名单回归。"""

import io
import json
import stat
from pathlib import Path
from uuid import UUID

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.models import Sum
from django.test import Client

from apps.core.demo import (
    DEMO_SESSION_KEY,
    SECOND_DEMO_STORE_ID,
    SECOND_SEED_VERSION,
    get_demo_owner,
)
from apps.core.management.commands.seed_demo import DEMO_STORE_ID, SEED_VERSION
from apps.core.models import AuditEvent, CommandReceipt, Membership, Store
from apps.finance.models import CashAccount, MoneyEvent
from apps.inventory.models import StockPosition
from apps.sales.models import SalesOrder

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.fixture
def two_demo_stores(settings: object) -> tuple[Store, Store, object]:
    """免登录测试只创建固定虚构身份，不依赖完整采购链。"""
    assert connection.vendor == "postgresql"
    assert connection.settings_dict["NAME"].startswith("test_")
    setattr(settings, "APP_ENV", "demo")
    setattr(settings, "DEMO_AUTO_LOGIN", True)
    first = Store.objects.create(
        id=DEMO_STORE_ID,
        name="模拟一店",
        is_demo=True,
        settings={"seed_version": SEED_VERSION},
    )
    second = Store.objects.create(
        id=SECOND_DEMO_STORE_ID,
        name="模拟二店",
        is_demo=True,
        settings={"seed_version": SECOND_SEED_VERSION},
    )
    owner = get_user_model().objects.create_user(username="demo-owner")
    for store in (first, second):
        Membership.objects.create(store=store, user=owner, role="owner")
    return first, second, owner


def test_existing_auto_session_can_use_second_seeded_store(two_demo_stores: tuple) -> None:
    """合法切到二店后继续保持原老板身份，不能被旧单店校验踢出。"""
    first, second, owner = two_demo_stores
    assert get_demo_owner().store_id == first.pk
    second_owner = get_demo_owner(store_id=second.pk)
    assert second_owner is not None and second_owner.user_id == owner.pk
    client = Client()
    assert client.get("/").status_code == 200
    session = client.session
    session["store_id"] = str(second.pk)
    session.save()
    response = client.get("/")
    assert response.status_code == 200
    assert client.session[DEMO_SESSION_KEY] == str(owner.pk)
    assert client.session["store_id"] == str(second.pk)
    assert response.context["demo_auto_login"] is True


@pytest.mark.parametrize(
    "invalid_scope", ["seed_version", "real_store", "inactive", "role", "other_store", "invalid_id"]
)
def test_second_demo_scope_is_strict(two_demo_stores: tuple, invalid_scope: str) -> None:
    """第二店不能放宽既有固定ID、初始化标记和当前岗位校验。"""
    _, second, owner = two_demo_stores
    client = Client()
    assert client.get("/").status_code == 200
    target = str(second.pk)
    if invalid_scope == "seed_version":
        second.settings["seed_version"] = SEED_VERSION
        second.save(update_fields=["settings"])
    elif invalid_scope == "real_store":
        second.is_demo = False
        second.save(update_fields=["is_demo"])
    elif invalid_scope == "inactive":
        Membership.objects.filter(store=second).update(is_active=False)
    elif invalid_scope == "role":
        Membership.objects.filter(store=second).update(role="sales")
    elif invalid_scope == "other_store":
        other = Store.objects.create(
            name="第三家模拟店", settings={"seed_version": SECOND_SEED_VERSION}
        )
        Membership.objects.create(store=other, user=owner, role="owner")
        target = str(other.pk)
    else:
        target = "not-a-uuid"
    assert get_demo_owner(store_id=target) is None
    session = client.session
    session["store_id"] = target
    session.save()
    response = client.post("/api/commands/product.create/", {}, content_type="application/json")
    assert response.status_code == 401
    assert "_auth_user_id" not in client.session
    assert DEMO_SESSION_KEY not in client.session
    assert not CommandReceipt.objects.exists()
    assert not AuditEvent.objects.exists()


@pytest.mark.parametrize("active", [False, True])
def test_real_membership_revokes_both_demo_stores_but_not_manual_login(
    two_demo_stores: tuple,
    active: bool,
) -> None:
    """任何真实店关联都阻断自动认领；手动凭据会话仍按常规权限使用。"""
    first, second, owner = two_demo_stores
    auto = Client()
    assert auto.get("/").status_code == 200
    session = auto.session
    session["store_id"] = str(second.pk)
    session.save()
    real = Store.objects.create(name="仅作拒绝测试的真实店标志", is_demo=False)
    Membership.objects.create(store=real, user=owner, role="owner", is_active=active)
    for store in (first, second):
        assert get_demo_owner(store_id=store.pk) is None
    assert auto.get("/").status_code == 302
    assert DEMO_SESSION_KEY not in auto.session
    anonymous = Client()
    assert anonymous.get("/").status_code == 302
    assert "_auth_user_id" not in anonymous.session
    manual = Client()
    manual.force_login(owner)
    assert manual.get("/").status_code == 200
    assert manual.session["_auth_user_id"] == str(owner.pk)
    assert DEMO_SESSION_KEY not in manual.session


def _store_snapshot(store_id: UUID) -> dict:
    """逐表比较原店完整行，防止只比行数漏掉余额、金额或历史字段覆盖。"""
    result = {"store": Store.objects.filter(pk=store_id).values().get()}
    for model in apps.get_models():
        if any(field.name == "store" for field in model._meta.fields):
            result[model._meta.label] = list(
                model.objects.filter(store_id=store_id).order_by("pk").values()
            )
    return result


def _seed_first(tmp_path: Path) -> tuple[Path, dict, dict]:
    """完整S01命令生成原账本和私有账号文件，捕获不可变的基线。"""
    path = tmp_path / "first.json"
    call_command("seed_demo", access_file=str(path), stdout=io.StringIO())
    return (
        path,
        _store_snapshot(DEMO_STORE_ID),
        dict(get_user_model().objects.values_list("username", "password")),
    )


def test_second_seed_is_playable_private_and_preserves_first_store(tmp_path: Path) -> None:
    """二店业务钱货勾稽、员工独立，复跑不变更任一既有账本、密码或凭据。"""
    first_access, first_snapshot, first_passwords = _seed_first(tmp_path)
    first_bytes = first_access.read_bytes()
    second_access = tmp_path / "second.json"
    output = io.StringIO()
    call_command("seed_second_store", access_file=str(second_access), stdout=output)
    assert _store_snapshot(DEMO_STORE_ID) == first_snapshot
    assert first_access.read_bytes() == first_bytes
    for username, password in first_passwords.items():
        assert get_user_model().objects.get(username=username).password == password
    second = Store.objects.get(pk=SECOND_DEMO_STORE_ID)
    assert second.is_demo and second.settings["seed_version"] == SECOND_SEED_VERSION
    assert second.name and second.name != Store.objects.get(pk=DEMO_STORE_ID).name
    assert Membership.objects.filter(store=second).count() == 5
    assert Membership.objects.get(store=second, role="owner").user.username == "demo-owner"
    document = json.loads(second_access.read_bytes())
    assert document["owner_username"] == "demo-owner"
    assert len(document["accounts"]) == 4
    assert stat.S_IMODE(second_access.stat().st_mode) == 0o600
    assert stat.S_IMODE(second_access.parent.stat().st_mode) == 0o700
    for account in document["accounts"]:
        user = get_user_model().objects.get(username=account["username"])
        assert user.check_password(account["password"])
        assert account["password"] not in output.getvalue()
        assert Membership.objects.get(user=user, store=second).role == account["role"]
        assert not Membership.objects.filter(user=user, store_id=DEMO_STORE_ID).exists()
    assert StockPosition.objects.filter(store=second).aggregate(
        quantity=Sum("quantity"), reserved=Sum("reserved_quantity"), value=Sum("value")
    ) == {"quantity": 160, "reserved": 20, "value": 5200}
    assert SalesOrder.objects.get(store=second).total_amount == 1152
    assert not SalesOrder.objects.get(store=second).events.exists()
    assert CashAccount.objects.get(store=second).balance == 500
    assert MoneyEvent.objects.filter(store=second).aggregate(amount=Sum("amount"))["amount"] == 500
    assert (
        CommandReceipt.objects.filter(store=second).count()
        == AuditEvent.objects.filter(store=second).count()
    )
    assert not CommandReceipt.objects.filter(store=second, is_complete=False).exists()
    second_snapshot = _store_snapshot(SECOND_DEMO_STORE_ID)
    passwords = dict(get_user_model().objects.values_list("username", "password"))
    access_bytes = second_access.read_bytes()
    call_command("seed_second_store", access_file=str(second_access), stdout=output)
    assert _store_snapshot(DEMO_STORE_ID) == first_snapshot
    assert _store_snapshot(SECOND_DEMO_STORE_ID) == second_snapshot
    assert dict(get_user_model().objects.values_list("username", "password")) == passwords
    assert second_access.read_bytes() == access_bytes
    assert "未重复过账" in output.getvalue()


@pytest.mark.parametrize(
    "conflict", ["missing_first", "real_member", "reserved_store", "username", "access_file"]
)
def test_second_seed_refuses_takeover_or_credential_overwrite(
    tmp_path: Path, conflict: str
) -> None:
    """初始化冲突在写入前拒绝，已有账号密码、真实关系和任意文件均保留。"""
    if conflict != "missing_first":
        _seed_first(tmp_path)
    second_access = tmp_path / "second.json"
    if conflict == "real_member":
        real = Store.objects.create(name="已有正式店", is_demo=False)
        Membership.objects.create(
            store=real,
            user=get_user_model().objects.get(username="demo-owner"),
            role="owner",
            is_active=False,
        )
    elif conflict == "reserved_store":
        Store.objects.create(id=SECOND_DEMO_STORE_ID, name="已有门店", is_demo=False)
    elif conflict == "username":
        get_user_model().objects.create_user(username="demo2-sales")
    elif conflict == "access_file":
        second_access.write_text("已有私有内容", encoding="utf-8")
    snapshots = {store.pk: _store_snapshot(store.pk) for store in Store.objects.all()}
    users = list(get_user_model().objects.order_by("pk").values())
    with pytest.raises(CommandError):
        call_command("seed_second_store", access_file=str(second_access), stdout=io.StringIO())
    assert {store.pk: _store_snapshot(store.pk) for store in Store.objects.all()} == snapshots
    assert list(get_user_model().objects.order_by("pk").values()) == users
    if conflict == "access_file":
        assert second_access.read_text(encoding="utf-8") == "已有私有内容"
    else:
        assert not second_access.exists()


def test_second_seed_business_failure_rolls_back_without_touching_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """中间采购失败整批回滚，保留原店并允许下一次完整重试。"""
    import apps.core.management.commands.seed_second_store as seed_module

    _, original, passwords = _seed_first(tmp_path)
    execute = seed_module.execute_command
    calls = 0

    def interrupted(*args: object, **kwargs: object) -> dict:
        nonlocal calls
        calls += 1
        if calls == 8:
            raise CommandError("模拟二店第八步失败")
        return execute(*args, **kwargs)

    monkeypatch.setattr(seed_module, "execute_command", interrupted)
    second_access = tmp_path / "second.json"
    with pytest.raises(CommandError, match="第八步"):
        call_command("seed_second_store", access_file=str(second_access), stdout=io.StringIO())
    assert not Store.objects.filter(pk=SECOND_DEMO_STORE_ID).exists()
    assert _store_snapshot(DEMO_STORE_ID) == original
    assert dict(get_user_model().objects.values_list("username", "password")) == passwords
    assert not second_access.exists()
    monkeypatch.setattr(seed_module, "execute_command", execute)
    call_command("seed_second_store", access_file=str(second_access), stdout=io.StringIO())
    assert Store.objects.filter(pk=SECOND_DEMO_STORE_ID).exists()
