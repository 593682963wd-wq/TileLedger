"""Exercise both first-start modes and the area estimator."""

import json
from datetime import date
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client
from django.utils import timezone

from apps.core.models import Membership, Store
from apps.sales.models import SalesOrder

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


def test_first_run_does_not_reseed_or_reset_passwords(settings, tmp_path: Path) -> None:
    settings.BASE_DIR = tmp_path
    settings.LEDGER_MODE = "demo"
    call_command("bootstrap")
    access = tmp_path / ".runtime/demo-access.json"
    original = access.read_bytes()
    assert access.stat().st_mode & 0o077 == 0
    stores = list(Store.objects.all())
    assert len(stores) == 2 and all(store.is_demo for store in stores)
    assert all(
        date.fromisoformat(s.settings["seed_business_date"]) == timezone.localdate() for s in stores
    )
    assert SalesOrder.objects.count() == 3
    call_command("bootstrap")
    assert access.read_bytes() == original
    assert SalesOrder.objects.count() == 3
    settings.LEDGER_MODE = "blank"
    with pytest.raises(CommandError):
        call_command("bootstrap")


def test_blank_ledger_is_isolated(settings, tmp_path: Path, client: Client) -> None:
    settings.BASE_DIR = tmp_path
    settings.LEDGER_MODE = "blank"
    call_command("bootstrap")
    data = json.loads((tmp_path / ".runtime/blank-access.json").read_text())["accounts"][0]
    assert client.login(username=data["username"], password=data["password"])
    assert not Store.objects.get().is_demo and not SalesOrder.objects.exists()
    assert "空白账本待确认" in client.get("/").content.decode()
    form = client.get("/commands/customer.create/")
    assert form.status_code == 200
    assert "模拟数据" not in form.content.decode()
    assert "演示账本" not in form.content.decode()
    with pytest.raises(CommandError):
        call_command("seed_demo")
    call_command("bootstrap", confirm_rules=True)
    call_command("bootstrap")
    assert Store.objects.get().settings["rules_confirmed"]
    assert "空白账本待确认" not in client.get("/").content.decode()
    settings.LEDGER_MODE = "demo"
    with pytest.raises(CommandError):
        call_command("bootstrap")


def test_estimate_with_loss_and_invalid_boxes(client: Client) -> None:
    assert client.get("/estimate/").status_code == 302
    user = get_user_model().objects.create_user(username="estimator")
    Membership.objects.create(user=user, role="sales", store=Store.objects.create(name="Demo"))
    client.force_login(user)
    default = client.get("/estimate/")
    assert default.context["estimate"]["loose"]["quantity"] == 58
    assert default.context["estimate"]["whole"]["boxes"] == 15
    assert "这里还没有记录" not in default.content.decode()
    data = dict(demand=24, length=1200, width=600, loss=5, box=2)
    assert client.get("/estimate/", data).context["estimate"]["whole"]["quantity"] == 36
    assert client.get("/estimate/", {**data, "box": 0}).context["estimate"] is None
    assert client.get("/estimate/", {**data, "loss": "NaN"}).context["estimate"] is None
    assert not SalesOrder.objects.exists()
