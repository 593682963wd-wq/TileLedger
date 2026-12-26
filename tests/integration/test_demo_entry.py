"""用独立PostgreSQL验证演示免登录和授权撤销。"""

import secrets
import subprocess
import sys
from dataclasses import dataclass
from datetime import date
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import User
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from apps.catalog.models import Product
from apps.core.demo import DEMO_SESSION_KEY
from apps.core.management.commands.seed_demo import DEMO_STORE_ID, SEED_VERSION
from apps.core.models import AuditEvent, CommandReceipt, Membership, Store

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@dataclass
class DemoData:
    """测试库最小虚构身份，不调用seed也不读取运行账本。"""

    store: Store
    owner: User
    membership: Membership


@pytest.fixture(autouse=True)
def demo_configuration(settings: object) -> None:
    """每个案例显式开启隔离演示环境，不依赖本机私有配置开关。"""
    setattr(settings, "APP_ENV", "demo")
    setattr(settings, "DEMO_AUTO_LOGIN", True)


@pytest.fixture
def demo_data() -> DemoData:
    """仅在独立测试库创建资格相符的S01身份。"""
    assert connection.vendor == "postgresql"
    database_name = connection.settings_dict["NAME"]
    assert isinstance(database_name, str)
    assert database_name.startswith("test_")
    store = Store.objects.create(
        id=DEMO_STORE_ID,
        name="免登录独立测试虚构门店",
        is_demo=True,
        settings={"seed_version": SEED_VERSION},
    )
    owner = get_user_model().objects.create_user(username="demo-owner")
    membership = Membership.objects.create(store=store, user=owner, role="owner")
    return DemoData(store=store, owner=owner, membership=membership)


def assert_anonymous(client: Client) -> None:
    """验证现有客户端没有遗留自动登录身份或演示标记。"""
    assert "_auth_user_id" not in client.session
    assert DEMO_SESSION_KEY not in client.session


def product_payload() -> dict[str, str]:
    """正常表单输入用于证明仍经过统一命令与审计。"""
    return {
        "command_id": str(uuid4()),
        "business_date": date(2026, 10, 5).isoformat(),
        "name": "独立测试模拟商品",
        "sku": "AUTO-LOGIN-TEST",
        "base_unit": "片",
        "quantity_step": "1",
    }


def test_settings_default_auto_login_off() -> None:
    """独立进程核验默认关闭免登录。"""
    program = "from config import settings; print(settings.DEMO_AUTO_LOGIN)"
    environment = dict(
        SECRET_KEY=secrets.token_urlsafe(48),
        DATABASE_URL="postgresql://localhost/unused",
        APP_ENV="demo",
    )
    disabled = subprocess.run(
        [sys.executable, "-c", program],
        cwd=settings.BASE_DIR,
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    assert disabled.stdout.strip() == "False"


@pytest.mark.parametrize(
    ("app_env", "mode", "expected_error"),
    [
        ("production", "demo", "免登录体验只允许"),
        ("demo", "blank", "免登录体验只允许"),
        ("demo", "unknown", "LEDGER_MODE"),
    ],
)
def test_unsafe_auto_login_configuration_rejected(
    app_env: str, mode: str, expected_error: str
) -> None:
    """免登录不能在空白账本或生产环境启动，未知账本类型也必须拒绝。"""
    rejected = subprocess.run(
        [sys.executable, "-c", "from config import settings"],
        cwd=settings.BASE_DIR,
        env={
            "SECRET_KEY": secrets.token_urlsafe(48),
            "DATABASE_URL": "postgresql://localhost/unused",
            "APP_ENV": app_env,
            "LEDGER_MODE": mode,
            "DEMO_AUTO_LOGIN": "true",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert rejected.returncode != 0
    assert expected_error in rejected.stderr


def test_disabled_does_not_login(demo_data: DemoData, settings: object) -> None:
    """门店资格符合也不能在开关关闭时自动进入。"""
    setattr(settings, "DEMO_AUTO_LOGIN", False)
    client = Client()
    assert client.get("/").status_code == 302
    assert_anonymous(client)


def test_non_demo_runtime_rejected(demo_data: DemoData, settings: object) -> None:
    """覆盖配置也不能在生产环境绕过启动闸门。"""
    setattr(settings, "APP_ENV", "production")
    with pytest.raises(ImproperlyConfigured):
        Client().get("/")


@pytest.mark.parametrize("method", ["get", "head"])
def test_web_safe_entry_uses_normal_session(demo_data: DemoData, method: str) -> None:
    """网页GET/HEAD以唯一店主进入，登录页自然回到门店。"""
    client = Client()
    response = getattr(client, method)("/")
    assert response.status_code == 200
    assert client.session["_auth_user_id"] == str(demo_data.owner.pk)
    assert client.session[DEMO_SESSION_KEY] == str(demo_data.owner.pk)
    assert client.session["store_id"] == str(DEMO_STORE_ID)
    assert response.context["demo_auto_login"] is True
    assert response.context["is_demo"] is True
    assert client.get("/login/").status_code == 302


@pytest.mark.parametrize(
    "invalid",
    [
        "real_store",
        "seed_version",
        "inactive_user",
        "username",
        "role",
        "inactive_member",
        "missing_member",
        "real_membership",
    ],
)
def test_candidate_mismatch_rejected(demo_data: DemoData, invalid: str) -> None:
    """任一资格不符保持匿名；不改密码或认领其它真实门店关系。"""
    password_hash = demo_data.owner.password
    if invalid == "real_store":
        Store.objects.filter(pk=DEMO_STORE_ID).update(is_demo=False)
    elif invalid == "seed_version":
        Store.objects.filter(pk=DEMO_STORE_ID).update(settings={"seed_version": "wrong"})
    elif invalid == "inactive_user":
        User.objects.filter(pk=demo_data.owner.pk).update(is_active=False)
    elif invalid == "username":
        User.objects.filter(pk=demo_data.owner.pk).update(username="another-owner")
    elif invalid == "role":
        Membership.objects.filter(pk=demo_data.membership.pk).update(role="finance")
    elif invalid == "inactive_member":
        Membership.objects.filter(pk=demo_data.membership.pk).update(is_active=False)
    elif invalid == "missing_member":
        demo_data.membership.delete()
    else:
        real_store = Store.objects.create(name="真实门店不可自动认领", is_demo=False)
        Membership.objects.create(
            store=real_store, user=demo_data.owner, role="owner", is_active=False
        )
    client = Client()
    assert client.get("/").status_code == 302
    assert_anonymous(client)
    demo_data.owner.refresh_from_db()
    assert demo_data.owner.password == password_hash


def test_wrong_store_id_no_fallback() -> None:
    """其它演示或真实门店店主都不能替代固定S01账本。"""
    owner = get_user_model().objects.create_user(username="demo-owner")
    for is_demo in (True, False):
        store = Store.objects.create(
            name="错误ID门店", is_demo=is_demo, settings={"seed_version": SEED_VERSION}
        )
        Membership.objects.create(store=store, user=owner, role="owner")
    client = Client()
    assert client.get("/").status_code == 302
    assert_anonymous(client)


@pytest.mark.parametrize(
    "revoked",
    [
        "inactive_member",
        "role",
        "inactive_user",
        "real_store",
        "seed_version",
        "real_membership",
        "switch_off",
        "store_scope",
        "marker_identity",
    ],
)
def test_existing_demo_session_revoked_before_post(
    demo_data: DemoData, settings: object, revoked: str
) -> None:
    """撤销后旧会话不能POST过账，当次请求不能自动重新授予身份。"""
    client = Client()
    assert client.get("/").status_code == 200
    if revoked == "inactive_member":
        Membership.objects.filter(pk=demo_data.membership.pk).update(is_active=False)
    elif revoked == "role":
        Membership.objects.filter(pk=demo_data.membership.pk).update(role="sales")
    elif revoked == "inactive_user":
        User.objects.filter(pk=demo_data.owner.pk).update(is_active=False)
    elif revoked == "real_store":
        Store.objects.filter(pk=DEMO_STORE_ID).update(is_demo=False)
    elif revoked == "seed_version":
        Store.objects.filter(pk=DEMO_STORE_ID).update(settings={})
    elif revoked == "real_membership":
        real_store = Store.objects.create(name="新增真实门店", is_demo=False)
        Membership.objects.create(store=real_store, user=demo_data.owner, role="sales")
    elif revoked == "switch_off":
        setattr(settings, "DEMO_AUTO_LOGIN", False)
    else:
        session = client.session
        session["store_id" if revoked == "store_scope" else DEMO_SESSION_KEY] = str(uuid4())
        session.save()
    response = client.post("/commands/product.create/", product_payload())
    assert response.status_code == 302
    assert_anonymous(client)
    assert not Product.objects.exists()
    assert not CommandReceipt.objects.exists()
    assert not AuditEvent.objects.exists()


def test_revocation_get_and_api_are_anonymous(demo_data: DemoData) -> None:
    """API写入与网页刷新都不能沿用已撤销的自动会话。"""
    client = Client()
    assert client.get("/").status_code == 200
    Membership.objects.filter(pk=demo_data.membership.pk).update(is_active=False)
    response = client.post("/api/commands/product.create/", {}, content_type="application/json")
    assert response.status_code == 401
    assert_anonymous(client)
    assert client.get("/").status_code == 302


@pytest.mark.parametrize(
    "path", ["/healthz", "/static/web/shop.css", "/static/missing.css", "/missing/"]
)
def test_non_web_entry_creates_no_session_or_owner_query(demo_data: DemoData, path: str) -> None:
    """静态/健康及未知路由没有免登录副作用或身份SQL。"""
    client = Client()
    with patch("apps.core.middleware.get_demo_owner", side_effect=AssertionError("不应查询店主")):
        with CaptureQueriesContext(connection) as captured:
            response = client.get(path)
    assert settings.SESSION_COOKIE_NAME not in response.cookies
    assert not any('"core_membership"' in item["sql"] for item in captured)


def test_anonymous_api_get_does_not_login(demo_data: DemoData) -> None:
    """业务API不是匿名体验入口。"""
    client = Client()
    assert client.get(f"/api/command-results/{uuid4()}/").status_code == 401
    assert_anonymous(client)


def test_probe_with_existing_demo_session_does_not_query_owner(demo_data: DemoData) -> None:
    """已有免登录会话也不让探针或样式触发额外身份SQL。"""
    client = Client()
    assert client.get("/").status_code == 200
    with patch("apps.core.middleware.get_demo_owner", side_effect=AssertionError("不应查询店主")):
        for path in ("/healthz", "/static/web/shop.css"):
            with CaptureQueriesContext(connection) as captured:
                client.get(path)
            assert not any('"core_membership"' in item["sql"] for item in captured)
    assert client.session["_auth_user_id"] == str(demo_data.owner.pk)


def test_anonymous_logout_get_does_not_create_demo_session(demo_data: DemoData) -> None:
    """只允许POST的退出地址不能作为匿名体验入口。"""
    client = Client()
    assert client.get("/logout/").status_code == 405
    assert settings.SESSION_COOKIE_NAME not in client.cookies


def test_anonymous_post_does_not_gain_write_access(demo_data: DemoData) -> None:
    """直接匿名POST不赋权，保留网页闸门和API角色拒绝。"""
    client = Client()
    assert client.post("/commands/product.create/", product_payload()).status_code == 302
    assert_anonymous(client)
    assert (
        client.post(
            "/api/commands/product.create/", {}, content_type="application/json"
        ).status_code
        == 401
    )
    assert not Product.objects.exists()


def test_csrf_and_command_audit_remain_effective(demo_data: DemoData) -> None:
    """免登录会话保留CSRF保护并实际执行命令、生成店主审计回执。"""
    client = Client(enforce_csrf_checks=True)
    payload = product_payload()
    assert client.post("/commands/product.create/", payload).status_code == 403
    assert settings.SESSION_COOKIE_NAME not in client.cookies
    response = client.get("/commands/product.create/")
    assert response.status_code == 200
    assert response.context["command_form"] is not None
    assert client.post("/commands/product.create/", payload).status_code == 403
    token = client.cookies[settings.CSRF_COOKIE_NAME].value
    response = client.post("/commands/product.create/", {**payload, "csrfmiddlewaretoken": token})
    assert response.status_code == 200
    assert response.context["receipt"] is not None
    receipt = CommandReceipt.objects.get(command_id=payload["command_id"])
    assert receipt.actor_id == demo_data.owner.pk
    assert receipt.store_id == DEMO_STORE_ID
    assert AuditEvent.objects.get(command=receipt).actor_id == demo_data.owner.pk
    assert Product.objects.filter(store_id=DEMO_STORE_ID, sku=payload["sku"]).count() == 1
    replay = client.post("/commands/product.create/", {**payload, "csrfmiddlewaretoken": token})
    assert replay.context["receipt"]["replayed"] is True


@pytest.mark.parametrize("role", ["owner", "finance", "sales", "warehouse", "driver"])
def test_manual_session_not_overwritten(demo_data: DemoData, settings: object, role: str) -> None:
    """正常已登录岗位与人工演示店主不受自动授权标记影响。"""
    user = (
        demo_data.owner
        if role == "owner"
        else get_user_model().objects.create_user(username=f"manual-{role}")
    )
    if role != "owner":
        Membership.objects.create(store=demo_data.store, user=user, role=role)
    client = Client()
    client.force_login(user)
    response = client.get("/", follow=True)
    assert response.status_code == 200
    assert client.session["_auth_user_id"] == str(user.pk)
    assert DEMO_SESSION_KEY not in client.session
    assert response.context["demo_auto_login"] is False
    setattr(settings, "DEMO_AUTO_LOGIN", False)
    assert client.get("/", follow=True).status_code == 200
    assert client.session["_auth_user_id"] == str(user.pk)


def test_manual_login_clears_auto_marker(demo_data: DemoData, settings: object) -> None:
    """从演示会话切换到手动凭据登录后，不继承可撤销的自动标记。"""
    password = secrets.token_urlsafe(32)
    manual = get_user_model().objects.create_user(username="manual-sales", password=password)
    Membership.objects.create(store=demo_data.store, user=manual, role="sales")
    client = Client()
    assert client.get("/").status_code == 200
    response = client.post("/login/", {"username": manual.username, "password": password})
    assert response.status_code == 302
    assert client.session["_auth_user_id"] == str(manual.pk)
    assert DEMO_SESSION_KEY not in client.session
    setattr(settings, "DEMO_AUTO_LOGIN", False)
    assert client.get("/").status_code == 200
