"""职责：保留原S01账本并原子建立可实玩的虚构二店。"""

import secrets
from datetime import date
from pathlib import Path
from typing import Any
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import connection, transaction
from django.db.models import Sum

from apps.core.commands import execute_command, get_membership
from apps.core.demo import SECOND_DEMO_STORE_ID, SECOND_SEED_VERSION, get_demo_owner
from apps.core.management.commands.seed_demo import DEMO_STORE_ID, _write_private_access
from apps.core.models import Membership, Store
from apps.finance.models import CashAccount, MoneyEvent
from apps.inventory.models import StockPosition
from apps.sales.models import SalesOrder

BUSINESS_DATE = date(2026, 10, 22)
STAFF_ROLES = ("finance", "sales", "warehouse", "driver")


class Command(BaseCommand):
    """仅新增第二家虚构店及员工，沿用既有老板身份且绝不重置密码。"""

    help = "在已初始化S01旁新增虚构S02；已有账本和凭据不覆盖，重复运行不重复过账。"

    def add_arguments(self, parser: CommandParser) -> None:
        """二店新员工凭据单独保存在私有文件中。"""
        parser.add_argument("--sample-date", type=date.fromisoformat, default=BUSINESS_DATE)
        parser.add_argument(
            "--access-file",
            default=str(Path(settings.BASE_DIR) / ".runtime" / "demo-second-access.json"),
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """同一事务生成独立账本；失败不留半成品，也不改变原店。"""
        if settings.LEDGER_MODE != "demo":
            raise CommandError("Sample orders are disabled for blank installations.")
        day = options["sample_date"]
        if connection.vendor != "postgresql":
            raise CommandError("双店演示必须使用隔离PostgreSQL。")
        access_path = Path(options["access_file"]).expanduser().absolute()
        wrote_access = False
        already_seeded = False
        try:
            with transaction.atomic():
                # 与原店初始化共用第一把应用锁，避免S01尚未提交时误判缺失。
                with connection.cursor() as cursor:
                    for lock_id in (7301, 7302):
                        cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [20261005, lock_id])
                owner = self._existing_owner()
                existing = Store.objects.select_for_update().filter(pk=SECOND_DEMO_STORE_ID).first()
                if existing is not None:
                    self._validate_existing(existing, owner)
                    already_seeded = True
                else:
                    usernames = [f"demo2-{role}" for role in STAFF_ROLES]
                    if get_user_model().objects.filter(username__in=usernames).exists():
                        raise CommandError("二店演示用户名已被占用，拒绝接管或重置密码。")
                    if access_path.exists() or access_path.is_symlink():
                        raise CommandError("已有二店凭据文件而无匹配账本，拒绝覆盖。")
                    store = Store.objects.create(
                        id=SECOND_DEMO_STORE_ID,
                        name="模拟二店",
                        is_demo=True,
                        settings={
                            "driver_collection_enabled": False,
                            "payroll_capitalization_enabled": False,
                            "direct_delivery_enabled": False,
                            "demo_warning": "全部数据虚构，两店账本独立，非实际店规或完整月账",
                        },
                    )
                    users, access = self._create_members(store, owner)
                    evidence = self._seed_business(store, users, day)
                    store.settings.update(
                        {
                            "seed_version": SECOND_SEED_VERSION,
                            "seed_business_date": str(day),
                            "seed_evidence": evidence,
                        }
                    )
                    store.save(update_fields=["settings"])
                    _write_private_access(
                        access_path,
                        {
                            "is_demo": True,
                            "store_id": str(store.pk),
                            "seed_version": SECOND_SEED_VERSION,
                            "business_date": str(day),
                            "owner_username": owner.user.username,
                            "owner_note": "沿用原S01老板账号及密码，本次未读取或重置原密码。",
                            "accounts": access,
                        },
                    )
                    wrote_access = True
        except Exception:
            # 只清理本次独占创建的文件；原店凭据和用户指定的已有文件均不触碰。
            if wrote_access:
                access_path.unlink(missing_ok=True)
            raise
        self.stdout.write(
            "虚构二店已存在，未重复过账。"
            if already_seeded
            else "虚构二店已建立，原S01账本和密码保留。"
        )
        self.stdout.write(
            "老板沿用demo-owner；二店员工：" + "、".join(f"demo2-{role}" for role in STAFF_ROLES)
        )
        self.stdout.write(f"二店私有凭据文件：{access_path}")
        if already_seeded and not access_path.exists():
            self.stdout.write("本次路径没有凭据文件；未重置密码，请查找初次生成的私有文件。")

    def _existing_owner(self) -> Membership:
        """确认原演示老板且锁定既有授权，拒绝同名账号或真实店关联。"""
        owner = get_demo_owner()
        if owner is None:
            raise CommandError("先完成有效虚构S01初始化；真实店关联或身份不匹配时拒绝新增演示店。")
        get_membership(owner.user, DEMO_STORE_ID, lock=True)
        owner = get_demo_owner()
        if owner is None:
            raise CommandError("原演示老板身份已变化，拒绝继续初始化。")
        return owner

    def _validate_existing(self, store: Store, owner: Membership) -> None:
        """幂等重跑只核验原身份，不补写账号、改名、改账或补造凭据。"""
        if not store.is_demo or store.settings.get("seed_version") != SECOND_SEED_VERSION:
            raise CommandError("二店保留ID已有不匹配账本，拒绝接管或清空。")
        if not Membership.objects.filter(
            store=store, user_id=owner.user_id, role="owner", is_active=True
        ).exists():
            raise CommandError("已有二店老板关系发生变化，未重置或覆盖。")
        for role in STAFF_ROLES:
            if not Membership.objects.filter(
                store=store,
                role=role,
                user__username=f"demo2-{role}",
                user__is_active=True,
                is_active=True,
            ).exists():
                raise CommandError("已有二店账号或岗位发生变化，未重置或覆盖。")

    def _create_members(self, store: Store, owner: Membership) -> tuple[dict, list[dict]]:
        """仅老板跨店；员工随机独立密码，明文只交私有凭据文件。"""
        Membership.objects.create(store=store, user=owner.user, role="owner")
        users, access = {"owner": owner.user}, []
        for role in STAFF_ROLES:
            password = secrets.token_urlsafe(24)
            username = f"demo2-{role}"
            user = get_user_model().objects.create_user(username=username, password=password)
            Membership.objects.create(store=store, user=user, role=role)
            users[role] = user
            access.append({"username": username, "role": role, "password": password})
        return users, access

    def _seed_business(self, store: Store, users: dict, day: date) -> dict:
        """通过正式命令准备独立采购、可用库存、待发订单与模拟订金。"""

        def run(action: str, role: str = "owner", **payload: Any) -> dict:
            return execute_command(users[role], store.pk, action, uuid4(), day, payload)[
                "result"
            ]

        product = run("product.create", name="模拟二店600×1200瓷砖", sku="DEMO2-60120")
        run(
            "packaging.create",
            product_id=product["id"],
            pieces_per_box="2",
            area_basis="dimensions",
            length_mm="600",
            width_mm="1200",
        )
        run("price.set", product_id=product["id"], unit="sqm", unit_price="80")
        warehouse = run("warehouse.create", name="模拟二店独立仓库")
        supplier = run("supplier.create", name="模拟二店供应商")
        purchase = run(
            "purchase.create",
            supplier_id=supplier["id"],
            product_id=product["id"],
            quantity="160",
            goods_amount="4800",
        )
        receipt = run(
            "purchase.receive",
            purchase_id=purchase["id"],
            warehouse_id=warehouse["id"],
            quantity="160",
            batch_code="S02-B01",
            color_code="C02",
            freight_estimate="320",
            unloading_amount="80",
        )
        customer = run("customer.create", role="sales", name="模拟二店客户甲")
        order = run(
            "order.create",
            role="sales",
            customer_id=customer["id"],
            product_id=product["id"],
            quantity="20",
            unit_price="80",
            pricing_unit="sqm",
            service_amount="0",
        )
        account = run(
            "cash-account.create", name="模拟二店现金账户", channel="cash", opening_balance="0"
        )
        run(
            "payment.receive",
            role="sales",
            order_id=order["id"],
            account_id=account["id"],
            amount="500",
            evidence="虚构订金，仅供双店练习",
        )
        run(
            "inventory.reserve",
            line_id=order["line_id"],
            warehouse_id=warehouse["id"],
            batch_id=receipt["batch_id"],
            quantity="20",
        )
        worker = run(
            "worker.create",
            name="模拟二店司机",
            pay_type="monthly",
            piece_policy="included",
            user_id=users["driver"].pk,
        )
        trip = run(
            "trip.create",
            role="sales",
            driver_id=worker["id"],
            reference="模拟二店待发配送",
            vehicle_type="unknown",
            order_ids=[order["id"]],
            notes="虚构待发订单，未出库未签收",
        )
        inventory = StockPosition.objects.filter(store=store).aggregate(
            quantity=Sum("quantity"), reserved=Sum("reserved_quantity"), value=Sum("value")
        )
        if (
            inventory != {"quantity": 160, "reserved": 20, "value": 5200}
            or SalesOrder.objects.get(pk=order["id"], store=store).total_amount != 1152
            or CashAccount.objects.get(pk=account["id"], store=store).balance != 500
            or MoneyEvent.objects.filter(store=store).aggregate(amount=Sum("amount"))["amount"]
            != 500
        ):
            raise CommandError("虚构二店库存或订金验算未通过，整批已回滚。")
        return {
            "order": order["id"],
            "product": product["id"],
            "warehouse": warehouse["id"],
            "batch": receipt["batch_id"],
            "cash_account": account["id"],
            "driver_trip": trip["id"],
            "inventory_quantity": "160",
            "inventory_value": "5200.00",
            "reserved_quantity": "20",
            "order_amount": "1152.00",
            "deposit": "500.00",
        }
