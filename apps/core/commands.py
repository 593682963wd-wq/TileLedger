"""职责：统一权限、幂等、账期闸门和事务执行。"""

import hashlib
import importlib
import json
import logging
import time
from calendar import monthrange
from datetime import date
from typing import Any, Callable
from uuid import UUID

from django.contrib.auth.models import AnonymousUser, User
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import DataError, IntegrityError, OperationalError, transaction
from django.utils import timezone

from apps.core.contracts import BusinessError, CommandContext, validate_fields
from apps.core.models import (
    AccountingPeriod,
    AuditEvent,
    CommandReceipt,
    Membership,
    Store,
)

logger = logging.getLogger(__name__)
CommandHandler = Callable[[CommandContext, dict], dict]


def command_registry() -> dict[str, tuple[CommandHandler, tuple[str, ...]]]:
    """从已实现服务读取命令，不向未实现动作返回假成功。"""
    registry: dict[str, tuple[CommandHandler, tuple[str, ...]]] = {
        "period.close": (close_period, ("owner", "finance")),
        "period.review": (review_period, ("owner", "finance")),
    }
    for domain in ("catalog", "purchasing", "inventory", "sales", "delivery", "finance", "workforce"):
        try:
            module = importlib.import_module(f"apps.{domain}.services")
        except ModuleNotFoundError as exc:
            if exc.name not in {f"apps.{domain}", f"apps.{domain}.services"}:
                raise
            continue
        for action, definition in getattr(module, "COMMANDS", {}).items():
            if action in registry:
                raise RuntimeError(f"命令重复注册：{action}")
            registry[action] = definition
    return registry


def get_membership(user: User | AnonymousUser, store_id: Any, *, lock: bool = False) -> Membership:
    """每次动作重新核验账号和当前门店授权，不信任旧页面状态。"""
    if not user.is_authenticated or not user.is_active:
        raise BusinessError("请重新登录。", "unauthenticated", 401)
    try:
        memberships = Membership.objects.select_related("store", "user")
        if lock:
            # 角色撤销和账号停用必须与命令串行生效，不能只重读而留下新的检查后窗口。
            memberships = memberships.select_for_update(of=("self", "user"))
        return memberships.get(
            user_id=user.pk, user__is_active=True, store_id=store_id, is_active=True
        )
    except (Membership.DoesNotExist, ValueError, TypeError, ValidationError) as exc:
        raise BusinessError("你没有此门店的操作权限。", "forbidden", 403) from exc


def public_result(result: dict, role: str) -> dict:
    """当前无成本权限的角色收到有限回执，不复用旧角色的敏感结果。"""
    if role in {"owner", "finance"}:
        return result
    # 正向列举回执结构；新增金额字段默认不向销售、仓管、司机暴露。
    allowed = {"id", "order_id", "line_id", "product_id", "customer_id", "delivery_id",
               "return_id", "receipt_id", "purchase_id", "warehouse_id", "batch_id",
               "packaging_id", "trip_id", "work_id", "worker_id", "position_id",
               "version", "quantity", "confirmed_quantity", "damaged_quantity",
               "received_quantity", "reserved_quantity", "available_quantity",
               "status", "number", "unit", "base_unit", "pieces_per_box", "area_per_piece",
               "box_quantity", "loose_quantity", "sqm", "warnings", "message"}
    return {key: value for key, value in result.items() if key in allowed}


def execute_command(user: User | AnonymousUser, store_id: Any, action: str, command_id: Any, business_date: Any, payload: dict) -> dict:
    """事务内执行一次命令，同键回放在当前权限下先于账期状态判断。"""
    membership = get_membership(user, store_id)
    registry = command_registry()
    if action not in registry:
        raise BusinessError("此功能尚未开放。", "not_implemented", 422)
    handler, roles = registry[action]
    if membership.role not in roles:
        raise BusinessError("你没有执行此操作的权限。", "forbidden", 403)
    # 司机可报告任务，由店主核验后正式过账，避免缺少签收授权时自行记销售。
    if membership.role == "driver" and action != "work.report":
        raise BusinessError("请提交任务记录，由门店核验后确认。", "verification_required", 403)
    if not membership.store.is_demo and not membership.store.settings.get("rules_confirmed"):
        raise BusinessError("正式店规和期初尚未确认，暂不能正式过账。", "rules_unconfirmed", 409)
    try:
        command_uuid = UUID(str(command_id))
        day = business_date if isinstance(business_date, date) else date.fromisoformat(str(business_date))
    except (ValueError, TypeError) as exc:
        raise BusinessError("请提供有效动作ID和业务日期。") from exc
    if day.year < 2000 or day.year > 2100 or not isinstance(payload, dict):
        raise BusinessError("业务日期或表单格式不正确。")
    try:
        body = json.dumps({"action": action, "date": day.isoformat(), "payload": payload}, ensure_ascii=False, sort_keys=True, separators=(",", ":"), cls=DjangoJSONEncoder, allow_nan=False)
        digest = hashlib.sha256(body.encode()).hexdigest()
    except (TypeError, ValueError, RecursionError) as exc:
        raise BusinessError("表单包含无效字符、数字或过深结构，请核对输入。", "invalid_fields", 422) from exc
    for attempt in range(3):
        try:
            with transaction.atomic():
                membership = get_membership(user, store_id, lock=True)
                if membership.role not in roles or (membership.role == "driver" and action != "work.report"):
                    raise BusinessError("你没有执行此操作的权限。", "forbidden", 403)
                # 唯一约束及get_or_create内层保存点保护同一新动作并发初始化。
                receipt, _ = CommandReceipt.objects.get_or_create(store=membership.store, command_id=command_uuid, defaults={"action": action, "digest": digest, "actor": user, "business_date": day})
                receipt = CommandReceipt.objects.select_for_update().get(pk=receipt.pk)
                if receipt.actor_id != user.pk:
                    raise BusinessError("此动作不属于当前账号。", "forbidden", 403)
                if receipt.digest != digest:
                    raise BusinessError("同一动作ID对应了不同内容，请核对原结果。", "idempotency_conflict", 409)
                if receipt.is_complete:
                    return {"command_id": str(command_uuid), "action": action, "status": "committed", "result": public_result(receipt.result, membership.role), "replayed": True}
                # 单店人数少，统一账本锁保证跨月成本拆分、调费及封存也遵循同一顺序。
                # 授权关系及账号先锁，然后回执、账本、账期；业务域不得反向取其它回执。
                store = Store.objects.select_for_update().get(pk=membership.store_id)
                if not store.is_demo and not store.settings.get("rules_confirmed"):
                    raise BusinessError("正式店规和期初尚未确认，暂不能正式过账。", "rules_unconfirmed", 409)
                period, _ = AccountingPeriod.objects.get_or_create(store=store, month=day.replace(day=1))
                period = AccountingPeriod.objects.select_for_update().get(pk=period.pk)
                if period.status != "open":
                    raise BusinessError("该账期已锁定，请在开放期登记关联调整。", "period_closed", 409)
                ctx = CommandContext(store=store, user=membership.user, business_date=day, command_id=command_uuid)
                result = json.loads(json.dumps(handler(ctx, payload), cls=DjangoJSONEncoder))
                receipt.result, receipt.is_complete = result, True
                receipt.save(update_fields=["result", "is_complete", "updated_at"])
                AuditEvent.objects.create(store=store, command=receipt, action=action, actor_id=user.pk, business_date=day, payload={"entity_id": result.get("id", result.get("order_id")), "result_keys": sorted(result), "reason": str(payload.get("reason", ""))[:300]})
                return {"command_id": str(command_uuid), "action": action, "status": "committed", "result": public_result(result, membership.role), "replayed": False}
        except (KeyError, ValidationError) as exc:
            raise BusinessError("必要字段缺失或记录格式无效，请刷新表单后核对。", "invalid_fields", 422) from exc
        except DataError as exc:
            # 超长文本、NUL和数据库数值越界都应整体回滚，不将驱动异常及输入内容暴露出去。
            raise BusinessError("字段长度、字符或数值超出允许范围；本次修改已回滚。", "invalid_fields", 422) from exc
        except IntegrityError as exc:
            logger.warning("命令违反数据约束，action=%s sqlstate=%s", action, getattr(exc.__cause__, "sqlstate", None))
            raise BusinessError("记录重复或与当前状态冲突，请刷新核对；本次修改已回滚。", "data_conflict", 409) from exc
        except OperationalError as exc:
            code = getattr(exc.__cause__, "sqlstate", None)
            if code not in {"40001", "40P01"} or attempt == 2:
                logger.warning("门店命令数据库暂不可用，action=%s sqlstate=%s", action, code)
                raise BusinessError("数据库暂时繁忙，请用原动作ID核对后重试。", "database_busy", 503) from exc
            time.sleep(0.02 * (attempt + 1))
    raise BusinessError("动作暂不能完成，请核对原动作结果。", "database_busy", 503)


def close_period(ctx: CommandContext, payload: dict) -> dict:
    """在同一账期闸门内保存只读截止快照再锁定。"""
    validate_fields(payload, {"reason"})
    if not str(payload.get("reason", "")).strip():
        raise BusinessError("请填写本次锁账原因。")
    month = ctx.business_date.replace(day=1)
    month_end = month.replace(day=monthrange(month.year, month.month)[1])
    if ctx.business_date != month_end or month >= timezone.localdate().replace(day=1):
        raise BusinessError("仅可封存已结束的完整月份，请将业务日期选为该月最后一天。", "period_not_finished", 422)
    period = AccountingPeriod.objects.get(store=ctx.store, month=ctx.business_date.replace(day=1))
    from apps.reporting.selectors import period_report

    snapshot = period_report(ctx.store, period.month, month_end, prefer_snapshot=False)
    snapshot.update({"locked": True, "scope": "封存月报（按月结截止）",
                     "snapshot_at": timezone.now().isoformat(), "close_reason": str(payload["reason"]).strip()[:300]})
    period.snapshot = json.loads(json.dumps(snapshot, cls=DjangoJSONEncoder))
    period.status = "closed"
    period.closed_at = timezone.now()
    period.version += 1
    period.save()
    return {"id": str(period.id), "month": period.month.isoformat(), "version": period.version, "status": "closed", "snapshot": period.snapshot}


def review_period(ctx: CommandContext, payload: dict) -> dict:
    """由店主或财务声明本月资料核对范围；待确认来源仍会阻止完整利润。"""
    validate_fields(payload, {"payroll_complete", "expenses_complete", "cash_complete", "reason"})
    if not str(payload.get("reason", "")).strip():
        raise BusinessError("请记录核对依据，不能仅凭勾选视为对账完成。")
    month = ctx.business_date.isoformat()[:7]
    settings = dict(ctx.store.settings)
    for key in ("payroll_complete", "expenses_complete", "cash_complete"):
        value = payload.get(key)
        if not isinstance(value, bool):
            raise BusinessError("完整性核对项必须明确选择已核对或尚未完整。")
        setting_key = key + "_months"
        values = set(settings.get(setting_key, []))
        if value:
            values.add(month)
        else:
            values.discard(month)
        settings[setting_key] = sorted(values)
    ctx.store.settings = settings
    ctx.store.save(update_fields=["settings"])
    return {"id": str(ctx.store.id), "month": month, "review": {key: payload[key] for key in ("payroll_complete", "expenses_complete", "cash_complete")}}
