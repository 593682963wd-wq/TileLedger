"""职责：商品及不可覆盖的箱规与价格版本。"""

from django.db import models

from apps.core.models import StoreModel


class Product(StoreModel):
    """以基础单位和步长定义独立商品。"""

    name = models.CharField(max_length=120)
    sku = models.CharField(max_length=60)
    base_unit = models.CharField(max_length=12, default="片")
    quantity_step = models.DecimalField(max_digits=18, decimal_places=6, default=1)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["store", "sku"], name="unique_product_sku")]


class PackagingVersion(StoreModel):
    """面积依据与包装换算快照来源。"""

    product = models.ForeignKey(
        Product, on_delete=models.PROTECT, related_name="packaging_versions"
    )
    pieces_per_box = models.PositiveIntegerField()
    area_per_piece = models.DecimalField(max_digits=18, decimal_places=6, null=True)
    area_basis = models.CharField(max_length=20)
    length_mm = models.DecimalField(max_digits=12, decimal_places=3, null=True)
    width_mm = models.DecimalField(max_digits=12, decimal_places=3, null=True)
    effective_date = models.DateField()


class PriceVersion(StoreModel):
    """新报价使用的价格，不重算历史订单。"""

    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    unit = models.CharField(max_length=12)
    unit_price = models.DecimalField(max_digits=18, decimal_places=6)
    effective_date = models.DateField()
