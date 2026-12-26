"""职责：跨模块输入、版本与门店范围合同。"""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, TypeVar, cast
from uuid import UUID

from django.contrib.auth.models import User
from django.core.exceptions import ObjectDoesNotExist, ValidationError

from apps.core.models import Store, StoreModel

ModelType = TypeVar("ModelType", bound=StoreModel)


class BusinessError(Exception):
    """携带稳定错误代码与中文恢复提示的业务拒绝。"""

    def __init__(self, message: str, code: str = "validation", status: int = 422) -> None:
        super().__init__(message)
        self.message, self.code, self.status = message, code, status


@dataclass(frozen=True)
class CommandContext:
    """一次过账的已授权作用域，所有副作用共享外层事务。"""

    store: Store
    user: User
    business_date: date
    command_id: UUID


def validate_fields(payload: dict, allowed: set[str]) -> None:
    """拒绝多余字段，避免客户端伪造服务器计算值或悄悄忽略拼错参数。"""
    if not isinstance(payload, dict) or any(not isinstance(key, str) for key in payload) or set(payload) - allowed:
        raise BusinessError("表单含有此操作不接受的字段，请刷新后重试。", "unknown_fields", 422)


def parse_decimal(value: Any, places: int = 6, positive: bool = False) -> Decimal:
    """拒绝浮点、非有限、越界及超精度数据，返回有界Decimal。"""
    if isinstance(value, (float, bool)) or value is None:
        raise BusinessError("数量和金额请按有效十进制文本填写。")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise BusinessError("请输入有效数字。") from exc
    # copy_abs不应用当前Decimal精度/指数上下文，极端指数应由范围校验拒绝而非先溢出。
    if not result.is_finite() or result.copy_abs() > Decimal("1000000000"):
        raise BusinessError("数字不是有效值或超出可录范围。")
    exponent = result.as_tuple().exponent
    if not isinstance(exponent, int) or exponent < -places:
        raise BusinessError(f"最多保留{places}位小数。")
    if positive and result <= 0:
        raise BusinessError("数量或金额必须大于零。")
    return result


def money(value: Any) -> Decimal:
    """内部金额按人民币分四舍五入，外部超精度金额先由入口验证。"""
    return parse_decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def quantity(value: Any, step: Any = "1") -> Decimal:
    """验证基础数量与商品步长；整片瓷砖不接受小数片。"""
    amount = parse_decimal(value, positive=True)
    increment = parse_decimal(step, positive=True)
    if amount % increment:
        raise BusinessError(f"数量必须是{increment}的整数倍。")
    return amount


def get_scoped(model: type[ModelType], ctx: CommandContext, object_id: Any, lock: bool = True) -> ModelType:
    """只读取当前门店对象，越店引用不返回对象是否存在。"""
    queryset = model._default_manager.filter(store=ctx.store)
    if lock:
        queryset = queryset.select_for_update()
    try:
        return cast(ModelType, queryset.get(pk=object_id))
    except (ObjectDoesNotExist, ValueError, TypeError, ValidationError) as exc:
        raise BusinessError("记录不存在或你没有查看权限。", "not_found", 404) from exc


def check_version(obj: StoreModel, payload: dict) -> None:
    """页面提供版本时拒绝旧版本；库存并发校验仍在锁内完成。"""
    expected = payload.get("expected_version")
    if expected is not None and str(expected) != str(obj.version):
        raise BusinessError("记录已被更新，请刷新后核对再提交。", "version_conflict", 409)


def bump_version(obj: StoreModel) -> None:
    """在持锁状态下递增业务对象版本。"""
    obj.version += 1
    obj.save()
