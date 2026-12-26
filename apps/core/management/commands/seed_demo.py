"""职责：通过正式命令原子生成可重复的五岗位虚构S01演示。"""

import json
import os
import secrets
import tempfile
from datetime import date
from pathlib import Path
from typing import Any
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import connection, transaction

from apps.core.commands import execute_command
from apps.core.demo import DEMO_STORE_ID, SEED_VERSION
from apps.core.models import Membership, Store
from apps.reporting.selectors import order_summary

BUSINESS_DATE = date(2026, 10, 5)
ROLES = ("owner", "finance", "sales", "warehouse", "driver")


def _write_private_access(path: Path, document: dict) -> None:
    """独占发布0600凭据文件，拒绝覆盖已有文件和符号链接。"""
    default_parent = Path(settings.BASE_DIR) / ".runtime"
    if path.parent.is_symlink():
        raise CommandError("凭据目录不能是符号链接。")
    new_parent = not path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if new_parent or path.parent == default_parent:
        path.parent.chmod(0o700)
    elif path.parent.stat().st_mode & 0o077:
        raise CommandError("指定凭据目录须先设为仅本人可读写（0700）。")
    handle, temporary_name = tempfile.mkstemp(prefix=".demo-access-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(handle, 0o600)
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(document, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # link的独占创建避免检查后被第三方文件替换，绝不覆盖用户已有文件。
        os.link(temporary, path)
    except FileExistsError as exc:
        raise CommandError("凭据文件已存在，未覆盖；请核对是否对应已有演示账本。") from exc
    finally:
        temporary.unlink(missing_ok=True)


class Command(BaseCommand):
    """只在隔离PostgreSQL中首次建立虚构账本；成功标记后重复运行不改账。"""

    help = "建立五岗位虚构S01演示数据，随机凭据仅写私有文件，不清空已有账本。"

    def add_arguments(self, parser: CommandParser) -> None:
        """测试可将私有凭据输出到隔离目录。"""
        parser.add_argument("--sample-date", type=date.fromisoformat, default=BUSINESS_DATE)
        parser.add_argument(
            "--access-file", default=str(Path(settings.BASE_DIR) / ".runtime" / "demo-access.json")
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """同一外层事务内创建账号、门店、业务链和成功标记。"""
        if settings.LEDGER_MODE != "demo":
            raise CommandError("Sample orders are disabled for blank installations.")
        day = options["sample_date"]
        if connection.vendor != "postgresql":
            raise CommandError("演示账本必须使用隔离PostgreSQL，不能以SQLite替代。")
        access_path = Path(options["access_file"]).expanduser().absolute()
        wrote_access = False
        already_seeded = False
        try:
            with transaction.atomic():
                # 固定应用锁保护首次创建不存在门店的并发初始化。
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [20261005, 7301])
                existing = Store.objects.select_for_update().filter(pk=DEMO_STORE_ID).first()
                if existing:
                    if (
                        not existing.is_demo
                        or existing.settings.get("seed_version") != SEED_VERSION
                    ):
                        raise CommandError("保留ID已有不匹配账本，拒绝接管或清空。")
                    self._validate_seed_members(existing)
                    already_seeded = True
                else:
                    names = [f"demo-{role}" for role in ROLES]
                    if get_user_model().objects.filter(username__in=names).exists():
                        raise CommandError(
                            "演示用户名已被已有账号使用，拒绝重置密码或接管其它账本。"
                        )
                    if access_path.exists() or access_path.is_symlink():
                        raise CommandError("已有凭据文件而没有匹配演示账本，拒绝覆盖。")
                    store = Store.objects.create(
                        id=DEMO_STORE_ID,
                        name="模拟一店",
                        is_demo=True,
                        settings={
                            "driver_collection_enabled": False,
                            "payroll_capitalization_enabled": False,
                            "direct_delivery_enabled": False,
                            "demo_warning": "全部数据虚构，非实际店规或完整月账",
                        },
                    )
                    users, access = self._create_users(store)
                    evidence = self._seed_business(store, users, day)
                    store.settings.update(
                        {
                            "seed_version": SEED_VERSION,
                            "seed_business_date": str(day),
                            "seed_evidence": evidence,
                        }
                    )
                    store.save(update_fields=["settings"])
                    _write_private_access(
                        access_path,
                        {
                            "is_demo": True,
                            "store_id": str(store.id),
                            "seed_version": SEED_VERSION,
                            "business_date": str(day),
                            "accounts": access,
                        },
                    )
                    wrote_access = True
        except Exception:
            # 若业务或数据库提交失败，清理本次独占创建的凭据文件；不碰既有文件。
            if wrote_access:
                access_path.unlink(missing_ok=True)
            raise
        self.stdout.write(
            "虚构演示已存在，未重复过账。"
            if already_seeded
            else "五岗位虚构演示已建立，S01金额与库存已核对。"
        )
        self.stdout.write("账号：" + "、".join(f"demo-{role}" for role in ROLES))
        self.stdout.write(f"私有凭据文件：{access_path}")
        if already_seeded and not access_path.exists():
            self.stdout.write(
                "提示：本次指定路径没有凭据文件；未重置既有账号密码，请查找初次生成的私有文件。"
            )

    def _validate_seed_members(self, store: Store) -> None:
        """重复运行只核对原演示账号身份，不为修复缺失而接管同名账号。"""
        for role in ROLES:
            if not Membership.objects.filter(
                store=store, role=role, user__username=f"demo-{role}", is_active=True
            ).exists():
                raise CommandError("已有演示账号或岗位发生变化，停止初始化；未重置或覆盖。")

    def _create_users(self, store: Store) -> tuple[dict, list[dict]]:
        """每岗位随机独立密码；只在本次内存和最终私有文件保留明文。"""
        users, access = {}, []
        for role in ROLES:
            password = secrets.token_urlsafe(24)
            username = f"demo-{role}"
            user = get_user_model().objects.create_user(username=username, password=password)
            Membership.objects.create(store=store, user=user, role=role)
            users[role] = user
            access.append({"username": username, "role": role, "password": password})
        return users, access

    def _seed_business(self, store: Store, users: dict, day: date) -> dict:
        """通过统一命令入口回放采购、签退、实收、费用和工资归属。"""

        def run(action: str, role: str = "owner", **payload: Any) -> dict:
            return execute_command(users[role], store.id, action, uuid4(), day, payload)[
                "result"
            ]

        product = run("product.create", name="虚构800×800瓷砖", sku="DEMO800")
        run(
            "packaging.create",
            product_id=product["id"],
            pieces_per_box="4",
            area_basis="dimensions",
            length_mm="800",
            width_mm="800",
        )
        run("price.set", product_id=product["id"], unit="sqm", unit_price="100")
        sanitary = run(
            "product.create",
            name="虚构洁具样例（尚未采购）",
            sku="DEMO-WASH",
            base_unit="件",
            quantity_step="1",
        )
        run("price.set", product_id=sanitary["id"], unit="piece", unit_price="800")
        warehouse = run("warehouse.create", name="虚构主仓A位")
        supplier = run("supplier.create", name="虚构供应商甲")
        purchase = run(
            "purchase.create",
            supplier_id=supplier["id"],
            product_id=product["id"],
            quantity="400",
            goods_amount="10000",
        )
        receipt = run(
            "purchase.receive",
            purchase_id=purchase["id"],
            warehouse_id=warehouse["id"],
            quantity="400",
            batch_code="S01-B01",
            color_code="C01",
            freight_estimate="800",
            unloading_amount="200",
        )
        customer_a = run("customer.create", role="sales", name="样板间 A")
        customer_b = run("customer.create", role="sales", name="样板间 B")
        order_a = run(
            "order.create",
            role="sales",
            customer_id=customer_a["id"],
            product_id=product["id"],
            quantity="60",
            unit_price="100",
            pricing_unit="sqm",
            service_amount="160",
        )
        order_b = run(
            "order.create",
            role="sales",
            customer_id=customer_b["id"],
            product_id=product["id"],
            quantity="40",
            unit_price="100",
            pricing_unit="sqm",
            service_amount="0",
        )
        account = run(
            "cash-account.create", name="虚构门店现金", channel="cash", opening_balance="0"
        )
        payment = {
            "order_id": order_a["id"],
            "account_id": account["id"],
            "evidence": "虚构演示凭据，无真实资金",
        }
        run("payment.receive", role="sales", **payment, amount="1000")
        reserve = {
            "line_id": order_a["line_id"],
            "warehouse_id": warehouse["id"],
            "batch_id": receipt["batch_id"],
        }
        run("inventory.reserve", **reserve, quantity="60")
        first = run(
            "order.dispatch", order_id=order_a["id"], line_id=order_a["line_id"], quantity="60"
        )
        run("delivery.confirm", delivery_id=first["id"], quantity="56", evidence="虚构首次签收56片")
        run(
            "delivery.damage",
            delivery_id=first["id"],
            quantity="4",
            reason="虚构签前损坏由店铺承担",
        )
        run("inventory.reserve", **reserve, quantity="4")
        second = run(
            "order.dispatch", order_id=order_a["id"], line_id=order_a["line_id"], quantity="4"
        )
        run(
            "delivery.confirm",
            delivery_id=second["id"],
            quantity="4",
            evidence="虚构补足4片，完成合同",
        )
        run("payment.receive", role="sales", **payment, amount="3000")
        returned = run(
            "return.receive", delivery_id=first["id"], quantity="4", reason="虚构完好余砖退4片"
        )
        run("return.inspect", return_id=returned["id"], result="saleable")
        run("return.credit", return_id=returned["id"])
        run("payment.refund", **payment, amount="256", reason="虚构退货贷项退款")
        run("purchase.adjust-cost", receipt_id=receipt["id"], actual_freight="1200")
        transport = run(
            "expense.create",
            source_key="DEMO-S01-trip480",
            category="transport",
            amount="480",
            status="confirmed",
            description="虚构首车费用A/B重量1200/800",
        )
        run(
            "expense.allocate",
            expense_id=transport["id"],
            method="weight",
            allocations=[
                {"order_id": order_a["id"], "basis": "1200"},
                {"order_id": order_b["id"], "basis": "800"},
            ],
        )
        extra = run(
            "expense.create",
            source_key="DEMO-S01-extra60",
            category="transport",
            amount="60",
            status="confirmed",
            description="虚构A补送费用",
        )
        run(
            "expense.allocate",
            expense_id=extra["id"],
            method="manual",
            allocations=[{"order_id": order_a["id"], "basis": "1"}],
        )
        worker = run(
            "worker.create",
            name="虚构月薪司机",
            pay_type="monthly",
            piece_policy="included",
            user_id=users["driver"].id,
        )
        payroll = run(
            "payroll.create",
            worker_id=worker["id"],
            source_key="DEMO-extra-6800-not-S01-total",
            month=day.replace(day=1).isoformat(),
            amount="6800",
            kind="fixed",
        )
        run(
            "payroll.allocate",
            payroll_id=payroll["id"],
            allocations=[
                {"order_id": order_a["id"], "amount": "140", "service_date": str(day)},
                {"order_id": order_b["id"], "amount": "80", "service_date": str(day)},
            ],
        )
        trip = run(
            "trip.create",
            role="sales",
            driver_id=worker["id"],
            reference="虚构B待出发车次",
            vehicle_type="unknown",
            order_ids=[order_b["id"]],
            notes="仅作派工练习，车辆来源待确认，B未出库未签收",
        )
        result = order_summary(store, order_a["id"])
        expected = {
            "revenue": "3744.00",
            "net_receipts": "3744.00",
            "cost": "1596.00",
            "loss": "114.00",
            "contribution": "1546.00",
        }
        if any(result[key] != value for key, value in expected.items()):
            raise CommandError("虚构S01财务验算未通过，整批初始化已回滚。")
        from django.db.models import Sum

        from apps.inventory.models import StockPosition

        inventory = (
            StockPosition.objects.filter(store=store)
            .exclude(state__in=["sold", "loss"])
            .aggregate(quantity=Sum("quantity"), value=Sum("value"))
        )
        if inventory != {"quantity": 340, "value": 9690}:
            raise CommandError("虚构S01库存验算未通过，整批初始化已回滚。")
        return {
            "order_a": order_a["id"],
            "order_b": order_b["id"],
            "driver_trip": trip["id"],
            "payroll_note": "6800仅为额外虚构工资源示例，S01并未给定完整工资池",
            "checks": expected,
            "inventory_quantity": "340",
            "inventory_value": "9690.00",
        }
