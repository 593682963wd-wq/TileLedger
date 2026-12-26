"""职责：门店、成员、账期、动作回执和审计结构。"""

import uuid
from collections.abc import Iterable

from django.conf import settings
from django.db import models
from django.db.models.base import ModelBase


class Store(models.Model):
    """隔离一份经营账本；示例店与真实数据模式明确区分。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100)
    is_demo = models.BooleanField(default=True)
    settings = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)


class StoreModel(models.Model):
    """携带门店范围、版本和记录时间的业务对象。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT)
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class AppendOnlyQuerySet(models.QuerySet):
    """禁止经普通ORM批改或删除已过账事件。"""

    def update(self, **kwargs: object) -> int:
        raise ValueError("已过账事件只能新增关联冲销，不能覆盖。")

    def delete(self) -> tuple[int, dict]:
        raise ValueError("已过账事件不能删除。")

    def bulk_update(self, objs: object, fields: object, batch_size: object = None) -> int:
        raise ValueError("已过账事件不能批量覆盖。")


class AppendOnlyModel(StoreModel):
    """仅追加的流水基类；业务纠错新增事件并引用原动作。"""

    objects = models.Manager.from_queryset(AppendOnlyQuerySet)()

    class Meta:
        abstract = True

    def save(self, force_insert: bool | tuple[ModelBase, ...] = False, force_update: bool = False,
             using: str | None = None, update_fields: Iterable[str] | None = None) -> None:
        """保留Django接口，同时禁止调用方通过更新参数覆盖原事件。"""
        if not self._state.adding or force_update or update_fields is not None:
            raise ValueError("已过账事件只能通过关联冲销更正。")
        super().save(force_insert=True, using=using)

    def delete(self, *args: object, **kwargs: object) -> tuple[int, dict]:
        raise ValueError("已过账事件不能删除。")


class Membership(StoreModel):
    """业务账号与门店角色，停用账号不得继续过账或查询。"""

    class Role(models.TextChoices):
        OWNER = "owner", "店主"
        FINANCE = "finance", "财务"
        SALES = "sales", "销售"
        WAREHOUSE = "warehouse", "仓库"
        DRIVER = "driver", "司机"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    role = models.CharField(max_length=20, choices=Role.choices)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["store", "user"], name="unique_store_member")]


class LoginThrottle(models.Model):
    """跨进程共享的短期登录计数；只保存带密钥摘要，不存账号或IP原文。"""

    key = models.CharField(primary_key=True, max_length=64)
    attempts = models.PositiveIntegerField(default=0)
    window_started = models.DateTimeField(db_index=True)


class AccountingPeriod(StoreModel):
    """所有过账和关账共享的月度数据库闸门。"""

    month = models.DateField()
    status = models.CharField(max_length=10, choices=[("open", "开放"), ("closed", "已锁定")], default="open")
    snapshot = models.JSONField(default=dict)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["store", "month"], name="unique_store_period")]


class CommandReceipt(StoreModel):
    """只有完整命令成功后提交的幂等动作结果。"""

    command_id = models.UUIDField()
    action = models.CharField(max_length=80)
    digest = models.CharField(max_length=64)
    result = models.JSONField(default=dict)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    business_date = models.DateField()
    is_complete = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["store", "command_id"], name="unique_store_command")]


class AuditEvent(AppendOnlyModel):
    """追加记录动作的操作者、日期和源回执，不保存付款原图或秘密。"""

    command = models.ForeignKey(CommandReceipt, on_delete=models.PROTECT)
    action = models.CharField(max_length=80)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    business_date = models.DateField()
    payload = models.JSONField(default=dict)

    class Meta:
        ordering = ["created_at", "id"]
