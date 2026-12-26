"""职责：每次发货、签收证据和分离退货动作。"""

from django.conf import settings
from django.db import models

from apps.core.models import AppendOnlyModel, StoreModel


class Delivery(StoreModel):
    """每次发货独立在途及责任司机，不由发货推断签收。"""

    order = models.ForeignKey(
        "sales.SalesOrder", on_delete=models.PROTECT, related_name="deliveries"
    )
    line = models.ForeignKey("sales.SalesOrderLine", on_delete=models.PROTECT)
    driver = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True)
    quantity = models.DecimalField(max_digits=18, decimal_places=6)
    confirmed_quantity = models.DecimalField(max_digits=18, decimal_places=6, default=0)
    damaged_quantity = models.DecimalField(max_digits=18, decimal_places=6, default=0)
    status = models.CharField(max_length=20, default="in_transit")
    business_date = models.DateField()
    command_id = models.UUIDField()


class ReceiptConfirmation(AppendOnlyModel):
    """签收证据摘要，照片本身不自动过账。"""

    delivery = models.ForeignKey(Delivery, on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=18, decimal_places=6)
    evidence = models.CharField(max_length=500)
    business_date = models.DateField()
    command_id = models.UUIDField()


class ReturnRecord(StoreModel):
    """原交付退货，实物、检验、价款动作各自独立。"""

    delivery = models.ForeignKey(Delivery, on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=18, decimal_places=6)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    status = models.CharField(max_length=20, default="inspection")
    credited = models.BooleanField(default=False)
    reason = models.CharField(max_length=500)
    positions = models.ManyToManyField("inventory.StockPosition")
    business_date = models.DateField()
    command_id = models.UUIDField()
