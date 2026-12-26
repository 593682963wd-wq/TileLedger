"""虚构演示初始化幂等、守恒及账号保护回归。"""

import io
import json
import secrets
import stat
from datetime import date
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models import Sum

from apps.core.management.commands.seed_demo import DEMO_STORE_ID, ROLES, SEED_VERSION
from apps.core.models import CommandReceipt, Membership, Store
from apps.finance.models import MoneyEvent
from apps.inventory.models import StockPosition
from apps.reporting.selectors import order_summary, period_report
from apps.sales.models import SalesOrder
from apps.workforce.models import PayrollPool, WorkOrder

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def test_seed_demo_twice_is_private_idempotent_and_balanced(tmp_path: Path) -> None:
    """同命令两次不新增账、密码不输出、五岗可登录且S01钱货勾稽。"""
    access_file = tmp_path / "demo-access.json"
    output = io.StringIO()
    call_command("seed_demo", access_file=str(access_file), stdout=output)
    original = access_file.read_bytes()
    access = json.loads(original)
    store = Store.objects.get(pk=DEMO_STORE_ID)
    assert store.is_demo and store.settings["seed_version"] == SEED_VERSION
    assert stat.S_IMODE(access_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o700
    assert len(access["accounts"]) == 5
    for item in access["accounts"]:
        user = get_user_model().objects.get(username=item["username"])
        assert user.check_password(item["password"])
        assert item["password"] not in output.getvalue()
        assert item["role"] in ROLES
        assert Membership.objects.get(store=store, user=user).role == item["role"]
    tracked = [
        get_user_model(),
        Membership,
        SalesOrder,
        CommandReceipt,
        MoneyEvent,
        StockPosition,
        PayrollPool,
    ]
    counts = [model.objects.count() for model in tracked]
    call_command("seed_demo", access_file=str(access_file), stdout=output)
    assert [model.objects.count() for model in tracked] == counts
    assert access_file.read_bytes() == original
    assert "未重复过账" in output.getvalue()
    assert all(item["password"] not in output.getvalue() for item in access["accounts"])
    evidence = store.settings["seed_evidence"]
    result = order_summary(store, evidence["order_a"])
    assert {
        key: result[key] for key in ("revenue", "net_receipts", "cost", "loss", "contribution")
    } == {
        "revenue": "3744.00",
        "net_receipts": "3744.00",
        "cost": "1596.00",
        "loss": "114.00",
        "contribution": "1546.00",
    }
    inventory = (
        StockPosition.objects.filter(store=store)
        .exclude(state__in=["sold", "loss"])
        .aggregate(quantity=Sum("quantity"), value=Sum("value"))
    )
    assert inventory == {"quantity": 340, "value": 9690}
    assert StockPosition.objects.filter(store=store).aggregate(value=Sum("value"))["value"] == 11400
    assert MoneyEvent.objects.filter(store=store).aggregate(amount=Sum("amount"))["amount"] == 3744
    assert not SalesOrder.objects.get(pk=evidence["order_b"]).events.exists()
    assert (
        SalesOrder.objects.filter(store=store).exclude(created_by__username="demo-sales").count()
        == 0
    )
    assert WorkOrder.objects.filter(
        store=store,
        worker__user__username="demo-driver",
        status="assigned",
        order_id=evidence["order_b"],
    ).exists()
    assert period_report(store, date(2026, 10, 1), date(2026, 10, 31))["operating_profit"] is None


def test_seed_refuses_existing_username_without_takeover(tmp_path: Path) -> None:
    """遇到真实/其它账本同名账号拒绝，不重设密码、不写半套演示。"""
    password = secrets.token_urlsafe(32)
    original = get_user_model().objects.create_user(username="demo-owner", password=password)
    access_file = tmp_path / "demo-access.json"
    with pytest.raises(CommandError, match="拒绝"):
        call_command("seed_demo", access_file=str(access_file), stdout=io.StringIO())
    original.refresh_from_db()
    assert original.check_password(password)
    assert not Store.objects.filter(pk=DEMO_STORE_ID).exists()
    assert not access_file.exists()
    assert get_user_model().objects.count() == 1


def test_seed_business_failure_rolls_back_all_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """中途失败不留账号、门店、商品流水或凭据文件，便于原命令重试。"""
    import apps.core.management.commands.seed_demo as seed_module

    actual_execute = seed_module.execute_command
    calls = 0

    def interrupted(*args: object, **kwargs: object) -> dict:
        nonlocal calls
        calls += 1
        if calls == 8:
            raise CommandError("模拟第八个动作失败")
        return actual_execute(*args, **kwargs)

    monkeypatch.setattr(seed_module, "execute_command", interrupted)
    access_file = tmp_path / "demo-access.json"
    with pytest.raises(CommandError, match="模拟"):
        call_command("seed_demo", access_file=str(access_file), stdout=io.StringIO())
    assert not Store.objects.filter(pk=DEMO_STORE_ID).exists()
    assert not get_user_model().objects.filter(username__startswith="demo-").exists()
    assert not CommandReceipt.objects.exists()
    assert not access_file.exists()
