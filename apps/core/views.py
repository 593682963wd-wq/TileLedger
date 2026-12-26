"""职责：提供健康及统一业务命令HTTP边界。"""

import json
from typing import Any
from uuid import UUID

from django.db import DatabaseError, connection
from django.http import HttpRequest, JsonResponse
from django.views.decorators.http import require_GET, require_POST

from apps.core.commands import (
    command_registry,
    execute_command,
    get_membership,
    public_result,
)
from apps.core.contracts import BusinessError
from apps.core.models import CommandReceipt, Membership


def _reject_nonfinite_json(value: str) -> None:
    """严格遵守JSON数值规则，不把NaN/Infinity悄悄转换成可存储文本。"""
    raise ValueError("请求中不允许非有限数。")


def ensure_demo_store_access(request: HttpRequest, store_id: Any) -> None:
    """免登录身份的每个目标均限固定虚构双店，手动会话仍走正常授权。"""
    if not getattr(request, "demo_auto_login", False):
        return
    from apps.core.demo import get_demo_owner

    allowed = get_demo_owner(store_id=store_id)
    if allowed is None or allowed.user_id != request.user.pk:
        raise BusinessError("免登录体验只能访问已初始化的虚构门店。", "forbidden", 403)


@require_GET
def livez(request: HttpRequest) -> JsonResponse:
    """仅验证 Web 进程存活，避免托管平台反复唤醒空闲数据库。"""
    return JsonResponse({"status": "ok"})


@require_GET
def healthz(request: HttpRequest) -> JsonResponse:
    """检查数据库可连接，不返回连接配置、版本、数据量或秘密。"""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except DatabaseError:
        return JsonResponse({"status": "unavailable"}, status=503)
    return JsonResponse({"status": "ok"})


@require_POST
def command(request: HttpRequest, action: str) -> JsonResponse:
    """处理同源CSRF保护JSON；所有业务写入统一事务服务。"""
    try:
        data = json.loads(request.body, parse_constant=_reject_nonfinite_json)
        if not isinstance(data, dict):
            raise BusinessError("请求格式不正确。")
        store_id = data.get("store_id")
        if "store_id" not in data and request.user.is_authenticated:
            # 包含停用关系，防止撤掉旧店后把缺门店的旧请求改投剩下那店。
            memberships = Membership.objects.filter(user=request.user)
            if memberships.count() > 1:
                raise BusinessError("请明确本次操作的门店。", "store_required", 422)
            store_id = request.session.get("store_id")
            if store_id is None:
                member = memberships.filter(is_active=True).first()
                store_id = member.store_id if member else None
        ensure_demo_store_access(request, store_id)
        result = execute_command(request.user, store_id, action, data.get("command_id"), data.get("business_date"), data.get("payload", {}))
        return JsonResponse(result)
    except BusinessError as exc:
        return JsonResponse({"status": "rejected", "error_code": exc.code, "message": exc.message}, status=exc.status)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError, RecursionError):
        return JsonResponse({"status": "rejected", "error_code": "invalid_request", "message": "请求格式不正确，请刷新表单后重试。"}, status=422)


@require_GET
def command_result(request: HttpRequest, command_id: UUID) -> JsonResponse:
    """回读本人已提交动作，以当前权限过滤结果。"""
    try:
        membership = get_membership(request.user, request.GET.get("store_id", request.session.get("store_id")))
        ensure_demo_store_access(request, membership.store_id)
        receipt = CommandReceipt.objects.get(store=membership.store, command_id=command_id, actor_id=request.user.pk, is_complete=True)
        definition = command_registry().get(receipt.action)
        if definition is None or membership.role not in definition[1]:
            raise BusinessError("当前岗位无权查看此动作回执。", "forbidden", 403)
        return JsonResponse({"command_id": str(command_id), "action": receipt.action, "status": "committed", "result": public_result(receipt.result, membership.role)})
    except BusinessError as exc:
        return JsonResponse({"error_code": exc.code, "message": exc.message}, status=exc.status)
    except CommandReceipt.DoesNotExist:
        return JsonResponse({"status": "unknown", "message": "尚未查到该动作成功回执，请用原ID重试核对。"}, status=404)
