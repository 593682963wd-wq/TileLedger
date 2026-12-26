"""职责：人员协议、车次工单和工资来源归属。"""

from django.conf import settings
from django.db import models

from apps.core.models import AppendOnlyModel, StoreModel


class Worker(StoreModel):
    """人员计薪规则未知时显式保留未知，不自动增加计件应付。"""

    name = models.CharField(max_length=80)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True)
    pay_type = models.CharField(max_length=20, default="unknown")
    piece_policy = models.CharField(max_length=20, default="unknown")


class Trip(StoreModel):
    """车次和车辆来源；司机身份不等同于车辆所有权。"""

    driver = models.ForeignKey(Worker, on_delete=models.PROTECT)
    reference = models.CharField(max_length=100)
    vehicle_type = models.CharField(max_length=20, default="unknown")
    business_date = models.DateField()
    notes = models.CharField(max_length=500, blank=True)
    status = models.CharField(max_length=20, default="assigned")
    command_id = models.UUIDField()


class WorkOrder(StoreModel):
    """司机只读本人任务及提交作业，实际金额由财务另行确认。"""

    trip = models.ForeignKey(Trip, on_delete=models.PROTECT, related_name="work_orders")
    order = models.ForeignKey("sales.SalesOrder", on_delete=models.PROTECT)
    worker = models.ForeignKey(Worker, on_delete=models.PROTECT)
    status = models.CharField(max_length=20, default="assigned")
    work_type = models.CharField(max_length=30, default="transport")
    actual_quantity = models.DecimalField(max_digits=18, decimal_places=6, null=True)
    actual_unit = models.CharField(max_length=30, blank=True)
    evidence = models.CharField(max_length=250, blank=True)
    service_date = models.DateField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["trip", "order", "worker"], name="trip_order_worker_once"
            )
        ]


class PayrollPool(StoreModel):
    """工资唯一来源；估算劳动价值独立于真实应付和期间工资。"""

    worker = models.ForeignKey(Worker, on_delete=models.PROTECT)
    source_key = models.CharField(max_length=100)
    month = models.DateField()
    business_date = models.DateField()
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    paid_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    kind = models.CharField(max_length=20)
    rule_snapshot = models.JSONField(default=dict)
    command_id = models.UUIDField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["store", "source_key"], name="payroll_unique_source"),
            models.UniqueConstraint(
                fields=["store", "worker", "month"],
                condition=models.Q(kind="fixed"),
                name="worker_month_fixed_once",
            ),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="payroll_positive"),
            models.CheckConstraint(
                condition=models.Q(paid_amount__gte=0)
                & models.Q(paid_amount__lte=models.F("amount")),
                name="payroll_paid_bounded",
            ),
        ]


class PayrollAllocation(AppendOnlyModel):
    """保留工资所属期、作业日期和过账日期，归属仅重分类。"""

    pool = models.ForeignKey(PayrollPool, on_delete=models.PROTECT, related_name="allocations")
    order = models.ForeignKey("sales.SalesOrder", on_delete=models.PROTECT)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    service_date = models.DateField()
    business_date = models.DateField()
    command_id = models.UUIDField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["pool", "order"], name="payroll_order_once")]
