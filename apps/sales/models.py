"""职责：客户、成交快照及唯一销售事件账。"""

from django.conf import settings
from django.db import models

from apps.core.models import AppendOnlyModel, StoreModel


class Customer(StoreModel):
    """门店客户最少资料。"""

    name = models.CharField(max_length=120)
    phone = models.CharField(max_length=40, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True
    )


class SalesOrder(StoreModel):
    """合同金额不等于收入；收入只来自SalesEvent。"""

    customer = models.ForeignKey(Customer, on_delete=models.PROTECT)
    number = models.CharField(max_length=40)
    status = models.CharField(max_length=20, default="confirmed")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    service_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    service_confirmed = models.BooleanField(default=False)
    total_amount = models.DecimalField(max_digits=18, decimal_places=2)
    business_date = models.DateField()


class SalesOrderLine(StoreModel):
    """供货、需求、计价和箱规各保留原成交快照。"""

    order = models.ForeignKey(SalesOrder, on_delete=models.PROTECT, related_name="lines")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=18, decimal_places=6)
    delivered_quantity = models.DecimalField(max_digits=18, decimal_places=6, default=0)
    returned_quantity = models.DecimalField(max_digits=18, decimal_places=6, default=0)
    credited_quantity = models.DecimalField(max_digits=18, decimal_places=6, default=0)
    credited_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    recognized_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    unit_price = models.DecimalField(max_digits=18, decimal_places=6)
    net_amount = models.DecimalField(max_digits=18, decimal_places=2)
    pricing_unit = models.CharField(max_length=12)
    pricing_quantity = models.DecimalField(max_digits=18, decimal_places=6)
    demand_area = models.DecimalField(max_digits=18, decimal_places=6, null=True)
    packaging_snapshot = models.JSONField(default=dict)


class SalesEvent(AppendOnlyModel):
    """销售、成本、损失唯一追加来源，收款不在此记收入。"""

    order = models.ForeignKey(SalesOrder, on_delete=models.PROTECT, related_name="events")
    line = models.ForeignKey(SalesOrderLine, on_delete=models.PROTECT, null=True)
    kind = models.CharField(max_length=30)
    business_date = models.DateField()
    revenue = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    cost = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    loss = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    quantity = models.DecimalField(max_digits=18, decimal_places=6, default=0)
    command_id = models.UUIDField()
