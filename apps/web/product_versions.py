"""职责：按本店和业务日批量读取每款商品当时的有效版本。"""

from datetime import date
from typing import Any
from uuid import UUID

from apps.core.models import Membership


def effective_versions(
    model: Any, member: Membership, on_date: date, products: Any
) -> dict[UUID, Any]:
    """利用 PostgreSQL 的 DISTINCT ON 只传回每个商品最新且不晚于业务日的一条记录。"""
    versions = (
        model.objects.filter(
            store_id=member.store_id,
            product_id__in=products.values("pk"),
            effective_date__lte=on_date,
        )
        .order_by("product_id", "-effective_date", "-created_at", "-pk")
        .distinct("product_id")
    )
    return {row.product_id: row for row in versions}
