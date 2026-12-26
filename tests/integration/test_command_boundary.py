"""真实PostgreSQL验证命令权限、回滚及两连接并发。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connections
from django.db.models import Sum
from django.test import Client

from apps.core import commands
from apps.core.commands import execute_command, public_result
from apps.core.contracts import BusinessError
from apps.core.models import (
    AccountingPeriod,
    AuditEvent,
    CommandReceipt,
    Membership,
    Store,
)
from apps.finance.models import CashAccount, MoneyEvent
from apps.inventory.models import StockPosition
from tests.integration.test_s01_inventory import prepare

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]
DAY = date(2026, 10, 5)


@pytest.fixture
def env():
    """每例新建隔离账本；并发线程各用自己的数据库连接。"""
    user = get_user_model().objects.create_user(username="boundary-owner")
    store = Store.objects.create(name="命令边界虚构店", is_demo=True)
    Membership.objects.create(store=store, user=user, role="owner")

    def run(action, **payload):
        return execute_command(user, store.id, action, uuid4(), DAY, payload)["result"]

    data = prepare((run, store))
    data.update(user=user, account=run("cash-account.create", name="虚构现金", channel="cash"))
    return data


def pair(functions):
    """闸门放在事务外，避免测试自身等待已锁行造成伪死锁。"""
    barrier = Barrier(2)

    def invoke(function):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return function()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(invoke, function) for function in functions]
        return [future.result(timeout=30) for future in futures]


def envelope(data, action, payload, command_id=None, day=DAY):
    return execute_command(
        data["user"], data["store"].id, action, command_id or uuid4(), day, payload
    )


def test_replay_precedes_closed_period_and_digest_conflict(env, monkeypatch):
    """成功回执关账后仍可回放；改内容不能借同键再收钱。"""
    key = uuid4()
    payload = {
        "order_id": env["order"]["id"],
        "account_id": env["account"]["id"],
        "amount": "1000",
        "evidence": "虚构预付款",
    }
    first = envelope(env, "payment.receive", payload, key)
    monkeypatch.setattr(commands.timezone, "localdate", lambda: date(2026, 11, 1))
    envelope(env, "period.close", {"reason": "测试完整月封存"}, day=date(2026, 10, 31))
    replay = envelope(env, "payment.receive", payload, key)
    assert replay["replayed"] is True and replay["result"] == first["result"]
    with pytest.raises(BusinessError) as error:
        envelope(env, "payment.receive", {**payload, "amount": "999"}, key)
    assert error.value.code == "idempotency_conflict"
    with pytest.raises(BusinessError) as error:
        envelope(env, "payment.receive", payload)
    assert error.value.code == "period_closed"
    assert MoneyEvent.objects.filter(store=env["store"]).count() == 1


def test_missing_fields_duplicate_and_invalid_store_reject_without_receipt(env):
    """无效参数与重复SKU均整体回滚，不留下半完成的成功回执。"""
    before = CommandReceipt.objects.count()
    for action, payload in [
        ("payment.receive", {}),
        ("product.create", {"name": "重复", "sku": "DEMO800"}),
    ]:
        with pytest.raises(BusinessError):
            envelope(env, action, payload)
        assert CommandReceipt.objects.count() == before
    with pytest.raises(BusinessError) as error:
        execute_command(env["user"], "invalid-uuid", "product.create", uuid4(), DAY, {})
    assert error.value.status == 403


def test_handler_failure_rolls_back_business_and_audit(env, monkeypatch):
    """在业务半扣后注入失败，外层事务必须撤销业务、回执和审计。"""
    registry = commands.command_registry()
    before = (
        CashAccount.objects.count(),
        CommandReceipt.objects.count(),
        AuditEvent.objects.count(),
    )

    def fail(ctx, payload):
        CashAccount.objects.create(store=ctx.store, name="不应留下", channel="cash", balance="12")
        raise BusinessError("模拟最后一步失败")

    monkeypatch.setattr(
        commands, "command_registry", lambda: {**registry, "test.rollback": (fail, ("owner",))}
    )
    with pytest.raises(BusinessError):
        envelope(env, "test.rollback", {})
    assert (
        CashAccount.objects.count(),
        CommandReceipt.objects.count(),
        AuditEvent.objects.count(),
    ) == before


def test_downgraded_receipt_and_positive_projection(env):
    """岗位降权后，旧财务动作禁止读取；新增敏感字段默认隐藏。"""
    key = uuid4()
    envelope(
        env,
        "cash-account.create",
        {"name": "虚构测试账户", "channel": "cash", "opening_balance": "12000"},
        key,
    )
    member = Membership.objects.get(store=env["store"], user=env["user"])
    member.role = "driver"
    member.save()
    client = Client()
    client.force_login(env["user"])
    session = client.session
    session["store_id"] = str(env["store"].id)
    session.save()
    response = client.get(f"/api/command-results/{key}/")
    assert response.status_code == 403
    assert b"12000" not in response.content
    assert public_result(
        {
            "id": "x",
            "amount": "6800",
            "balance": "12000",
            "value": "80",
            "snapshot": {"internal_cost": 1},
        },
        "warehouse",
    ) == {"id": "x"}
    member.is_active = False
    member.save()
    assert client.get(f"/api/command-results/{key}/").status_code == 403


def test_append_only_event_cannot_overwrite(env):
    """已过账审计实例、批量更新与删除均不能悄悄改历史。"""
    event = AuditEvent.objects.first()
    for write in [
        lambda: event.save(),
        lambda: event.delete(),
        lambda: AuditEvent.objects.filter(pk=event.pk).update(action="changed"),
        lambda: AuditEvent.objects.filter(pk=event.pk).delete(),
    ]:
        with pytest.raises(ValueError):
            write()


@pytest.mark.concurrency
def test_concurrent_same_payment_commits_once(env):
    """两个真实连接重复点击同一收款只形成一条1000元流水。"""
    key = uuid4()
    payload = {
        "order_id": env["order"]["id"],
        "account_id": env["account"]["id"],
        "amount": "1000",
        "evidence": "并发虚构收款",
    }
    results = pair([lambda: envelope(env, "payment.receive", payload, key)] * 2)
    assert sorted(row["replayed"] for row in results) == [False, True]
    assert MoneyEvent.objects.filter(store=env["store"], kind="receipt").count() == 1
    assert CashAccount.objects.get(pk=env["account"]["id"]).balance == Decimal(1000)


@pytest.mark.concurrency
def test_concurrent_reservation_cannot_oversell(env):
    """两连接分别争抢最后可保留数量，失败方没有幽灵回执。"""
    payload = {
        "line_id": env["order"]["line_id"],
        "warehouse_id": env["warehouse"]["id"],
        "batch_id": env["receipt"]["batch_id"],
        "quantity": "60",
    }

    # 同一60片合同的两次独立保留，最多一次满足，不能保留120片。
    def reserve():
        try:
            return envelope(env, "inventory.reserve", payload)["status"]
        except BusinessError as error:
            return error.code

    before = CommandReceipt.objects.count()
    results = pair([reserve, reserve])
    assert results.count("committed") == 1
    assert StockPosition.objects.filter(store=env["store"]).aggregate(q=Sum("reserved_quantity"))[
        "q"
    ] == Decimal(60)
    assert CommandReceipt.objects.count() == before + 1


@pytest.mark.concurrency
def test_cross_month_dispatch_and_cost_adjustment_conserve_values(env):
    """不同月成本调整与拆分同时请求，统一账本锁保持所有去向守恒。"""
    env["run"](
        "inventory.reserve",
        line_id=env["order"]["line_id"],
        warehouse_id=env["warehouse"]["id"],
        batch_id=env["receipt"]["batch_id"],
        quantity="60",
    )
    pair(
        [
            lambda: envelope(
                env,
                "order.dispatch",
                {
                    "order_id": env["order"]["id"],
                    "line_id": env["order"]["line_id"],
                    "quantity": "60",
                },
            ),
            lambda: envelope(
                env,
                "purchase.adjust-cost",
                {"receipt_id": env["receipt"]["id"], "actual_freight": "1200"},
                day=date(2026, 11, 1),
            ),
        ]
    )
    positions = StockPosition.objects.filter(store=env["store"])
    assert positions.filter(state="saleable").aggregate(v=Sum("value"))["v"] == Decimal(9690)
    assert positions.filter(state="in_transit").aggregate(v=Sum("value"))["v"] == Decimal(1710)
    assert positions.aggregate(v=Sum("value"))["v"] == Decimal(11400)


@pytest.mark.concurrency
def test_close_racing_payment_preserves_cutoff(env, monkeypatch):
    """关账与入账争同一闸门：成功金额必在快照内，关后新动作必拒绝。"""
    monkeypatch.setattr(commands.timezone, "localdate", lambda: date(2026, 11, 1))
    payload = {
        "order_id": env["order"]["id"],
        "account_id": env["account"]["id"],
        "amount": "1000",
        "evidence": "月末虚构收款",
    }

    def receive():
        try:
            return envelope(env, "payment.receive", payload, day=date(2026, 10, 31))["status"]
        except BusinessError as error:
            return error.code

    result, closed = pair(
        [
            receive,
            lambda: envelope(env, "period.close", {"reason": "并发月结"}, day=date(2026, 10, 31)),
        ]
    )
    assert closed["status"] == "committed"
    assert result in {"committed", "period_closed"}
    snapshot = AccountingPeriod.objects.get(store=env["store"], month=date(2026, 10, 1)).snapshot
    balance = CashAccount.objects.get(pk=env["account"]["id"]).balance
    assert Decimal(snapshot["customer_net_receipts"]) == balance
    assert balance == (Decimal(1000) if result == "committed" else Decimal(0))


def test_current_month_and_midmonth_cannot_close(env, monkeypatch):
    monkeypatch.setattr(commands.timezone, "localdate", lambda: DAY)
    for day in [DAY, date(2026, 9, 15), date(2026, 10, 31)]:
        with pytest.raises(BusinessError) as error:
            envelope(env, "period.close", {"reason": "不合法截止"}, day=day)
        assert error.value.code == "period_not_finished"
