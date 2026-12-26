"""职责：物理批次、成本层、存量位置和保留。"""

from django.db import models

from apps.core.models import AppendOnlyModel, StoreModel


class Warehouse(StoreModel):
    """可明确命名仓位的库存位置。"""

    name = models.CharField(max_length=100)


class PhysicalBatch(StoreModel):
    """同色号和等级实物维度，与收货成本层分开。"""

    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT)
    batch_code = models.CharField(max_length=60)
    color_code = models.CharField(max_length=60)
    grade = models.CharField(max_length=40)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["store", "product", "batch_code", "color_code", "grade"],
                name="unique_physical_batch",
            )
        ]


class CostLayer(StoreModel):
    """每次收货独立成本；未知金额保持空值。"""

    receipt = models.OneToOneField(
        "purchasing.Receipt", on_delete=models.PROTECT, related_name="cost_layer"
    )
    batch = models.ForeignKey(PhysicalBatch, on_delete=models.PROTECT)
    received_quantity = models.DecimalField(max_digits=18, decimal_places=6)
    total_cost = models.DecimalField(max_digits=18, decimal_places=2, null=True)
    cost_status = models.CharField(max_length=20, default="confirmed")


class StockPosition(StoreModel):
    """互斥去向，已售和损失路径仍保留数量以承接迟到费用。"""

    layer = models.ForeignKey(CostLayer, on_delete=models.PROTECT, related_name="positions")
    warehouse = models.ForeignKey(Warehouse, on_delete=models.PROTECT)
    state = models.CharField(max_length=20, default="saleable")
    quantity = models.DecimalField(max_digits=18, decimal_places=6)
    reserved_quantity = models.DecimalField(max_digits=18, decimal_places=6, default=0)
    value = models.DecimalField(max_digits=18, decimal_places=2, null=True)
    order_line = models.ForeignKey("sales.SalesOrderLine", on_delete=models.PROTECT, null=True)
    delivery = models.ForeignKey("delivery.Delivery", on_delete=models.PROTECT, null=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gte=0), name="position_nonnegative_quantity"
            ),
            models.CheckConstraint(
                condition=models.Q(reserved_quantity__gte=0), name="position_nonnegative_reserved"
            ),
            models.CheckConstraint(
                condition=models.Q(reserved_quantity__lte=models.F("quantity")),
                name="position_reserved_lte_quantity",
            ),
            models.CheckConstraint(
                condition=models.Q(value__gte=0) | models.Q(value__isnull=True),
                name="position_nonnegative_value",
            ),
        ]


class Reservation(StoreModel):
    """保留只占用可售货，不复制实物数量。"""

    line = models.ForeignKey(
        "sales.SalesOrderLine", on_delete=models.PROTECT, related_name="reservations"
    )
    position = models.ForeignKey(StockPosition, on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=18, decimal_places=6)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gte=0), name="reservation_nonnegative"
            )
        ]


class StockMovement(AppendOnlyModel):
    """双端库存事件可重建所有成本位置，金额未知保持空。"""

    source = models.ForeignKey(
        StockPosition, on_delete=models.PROTECT, null=True, related_name="outgoing"
    )
    target = models.ForeignKey(
        StockPosition, on_delete=models.PROTECT, null=True, related_name="incoming"
    )
    quantity = models.DecimalField(max_digits=18, decimal_places=6)
    value = models.DecimalField(max_digits=18, decimal_places=2, null=True)
    kind = models.CharField(max_length=30)
    business_date = models.DateField()
    command_id = models.UUIDField()


class StockTransfer(StoreModel):
    """调拨在途单，目的仓分次验收而非发出即入库。"""

    source_position = models.ForeignKey(
        StockPosition, on_delete=models.PROTECT, related_name="transfers_out"
    )
    transit_position = models.OneToOneField(
        StockPosition, on_delete=models.PROTECT, related_name="transfer"
    )
    destination = models.ForeignKey(Warehouse, on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=18, decimal_places=6)
    received_quantity = models.DecimalField(max_digits=18, decimal_places=6, default=0)
    damaged_quantity = models.DecimalField(max_digits=18, decimal_places=6, default=0)
    status = models.CharField(max_length=20, default="in_transit")
    business_date = models.DateField()
    command_id = models.UUIDField()
