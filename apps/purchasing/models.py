"""职责：供应商、采购与独立分次收货来源。"""

from django.db import models

from apps.core.models import AppendOnlyModel, StoreModel


class Supplier(StoreModel):
    """最少必要供应商信息。"""

    name = models.CharField(max_length=120)


class PurchaseOrder(StoreModel):
    """单商品采购合同，收货不会覆盖原采购量。"""

    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT)
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=18, decimal_places=6)
    received_quantity = models.DecimalField(max_digits=18, decimal_places=6, default=0)
    goods_amount = models.DecimalField(max_digits=18, decimal_places=2, null=True)
    total_amount = models.DecimalField(max_digits=18, decimal_places=2, null=True)
    status = models.CharField(max_length=20, default="ordered")


class Receipt(StoreModel):
    """一次收货及可追溯暂估费用；调整保存独立流水。"""

    purchase = models.ForeignKey(PurchaseOrder, on_delete=models.PROTECT, related_name="receipts")
    quantity = models.DecimalField(max_digits=18, decimal_places=6)
    goods_amount = models.DecimalField(max_digits=18, decimal_places=2, null=True)
    freight_estimate = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    unloading_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    actual_freight = models.DecimalField(max_digits=18, decimal_places=2, null=True)
    business_date = models.DateField()
    command_id = models.UUIDField()


class CostAdjustment(AppendOnlyModel):
    """迟到费用只过账原暂估或前次实际的差额。"""

    receipt = models.ForeignKey(Receipt, on_delete=models.PROTECT)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    business_date = models.DateField()
    command_id = models.UUIDField()
