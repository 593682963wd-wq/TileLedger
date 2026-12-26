"""职责：商品、箱规和售价命令。"""

from datetime import date

from apps.core.contracts import (
    BusinessError,
    CommandContext,
    get_scoped,
    parse_decimal,
    validate_fields,
)

from .calculations import nonnegative
from .models import PackagingVersion, PriceVersion, Product


def product_create(ctx: CommandContext, payload: dict) -> dict:
    """创建商品，整数片与其它商品步长分开验证。"""
    validate_fields(payload, {"base_unit", "expected_version", "name", "quantity_step", "sku"})
    name, sku = str(payload.get("name", "")).strip(), str(payload.get("sku", "")).strip()
    if not name or not sku:
        raise BusinessError("商品名称和编码不能为空。")
    step = parse_decimal(payload.get("quantity_step", "1"), positive=True)
    unit = payload.get("base_unit", "片")
    if unit in {"片", "件", "套", "袋", "桶"} and step != 1:
        raise BusinessError("整件商品的数量步长应为1。")
    item = Product.objects.create(
        store=ctx.store, name=name, sku=sku, base_unit=unit, quantity_step=step
    )
    return {"id": str(item.id), "name": item.name, "version": item.version}


def packaging_create(ctx: CommandContext, payload: dict) -> dict:
    """新增包装版本，不改已有成交快照。"""
    validate_fields(
        payload,
        {
            "area_basis",
            "area_per_piece",
            "effective_date",
            "expected_version",
            "length_mm",
            "pieces_per_box",
            "product_id",
            "width_mm",
        },
    )
    product = get_scoped(Product, ctx, payload["product_id"])
    box = parse_decimal(payload["pieces_per_box"], places=0, positive=True)
    basis = payload.get("area_basis")
    if basis not in {"declared", "dimensions", "not_applicable"}:
        raise BusinessError("请明确面积依据。")
    length = width = area = None
    if basis == "dimensions":
        length = parse_decimal(payload["length_mm"], places=3, positive=True)
        width = parse_decimal(payload["width_mm"], places=3, positive=True)
        area = (length * width / 1000000).quantize(parse_decimal("0.000001"))
    elif basis == "declared":
        area = parse_decimal(payload["area_per_piece"], positive=True)
    if area is not None and area <= 0:
        raise BusinessError("单片面积必须大于零。")
    obj = PackagingVersion.objects.create(
        store=ctx.store,
        product=product,
        pieces_per_box=int(box),
        area_basis=basis,
        area_per_piece=area,
        length_mm=length,
        width_mm=width,
        effective_date=date.fromisoformat(payload.get("effective_date", str(ctx.business_date))),
    )
    return {"id": str(obj.id), "version": obj.version}


def price_set(ctx: CommandContext, payload: dict) -> dict:
    """追加挂牌价格版本。"""
    validate_fields(payload, {"expected_version", "product_id", "unit", "unit_price"})
    product = get_scoped(Product, ctx, payload["product_id"])
    unit = payload.get("unit", "piece")
    if unit not in {"piece", "sqm", "box"}:
        raise BusinessError("计价单位不支持。")
    obj = PriceVersion.objects.create(
        store=ctx.store,
        product=product,
        unit=unit,
        unit_price=nonnegative(payload["unit_price"], 6),
        effective_date=ctx.business_date,
    )
    return {"id": str(obj.id), "version": obj.version}


COMMANDS = {
    "product.create": (product_create, ("owner",)),
    "packaging.create": (packaging_create, ("owner",)),
    "price.set": (price_set, ("owner",)),
}
