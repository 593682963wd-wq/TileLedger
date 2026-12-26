"""职责：把实际业务命令转成中文、门店隔离的表单。"""

import uuid
from datetime import date
from typing import Any, cast
from urllib.parse import urlencode

from django import forms
from django.apps import apps
from django.urls import reverse
from django.utils import timezone

from apps.web.copy import ACTION_FIELD_LABELS, FIELD_HELP
from apps.web.product_versions import effective_versions

# 字段合同来自各业务服务；货币只以十进制字符串交给服务，不在页面计算。
LABELS = {
    "payroll_complete": "本月工资是否记全",
    "expenses_complete": "本月费用是否记全",
    "cash_complete": "本月收付款是否记全",
    "name": "名称",
    "sku": "商品型号",
    "base_unit": "按什么数货",
    "quantity_step": "每次计量的最小单位",
    "product_id": "商品",
    "pieces_per_box": "每箱片数",
    "area_per_piece": "每片面积（㎡）",
    "area_basis": "面积怎么确定",
    "length_mm": "长度（毫米）",
    "width_mm": "宽度（毫米）",
    "unit": "报价单位",
    "unit_price": "单价（元）",
    "supplier_id": "供应商",
    "quantity": "数量（片/件/袋/公斤）",
    "goods_amount": "货款（元）",
    "purchase_id": "采购单",
    "warehouse_id": "仓库",
    "batch_code": "批次",
    "color_code": "色号",
    "grade": "等级",
    "freight_estimate": "预计到货运费（元）",
    "unloading_amount": "单独收取的卸货费（元）",
    "actual_freight": "实际到货运费（元）",
    "receipt_id": "收货记录",
    "phone": "联系电话",
    "customer_id": "客户",
    "pricing_unit": "按什么报价",
    "demand_area": "需求面积（可不填）",
    "service_amount": "约定配送服务收费（元）",
    "discount": "整单优惠（元）",
    "order_id": "订单",
    "line_id": "订单里的哪种商品",
    "batch_id": "色号批次",
    "delivery_id": "出库配送单",
    "evidence": "收据、转账单号或说明",
    "reason": "原因",
    "return_id": "退货记录",
    "result": "检查结果",
    "account_id": "收付款账户",
    "channel": "账户类型",
    "opening_balance": "开始使用时的余额（元）",
    "amount": "金额（元）",
    "from_account_id": "从哪个账户转出",
    "to_account_id": "转到哪个账户",
    "source_key": "费用或工资单号",
    "category": "费用类型",
    "status": "确认状态",
    "description": "说明",
    "advanced_by": "垫付人（可不填）",
    "expense_id": "已记录的费用",
    "worker_id": "人员",
    "pay_type": "工资怎么算（演示设置）",
    "piece_policy": "计件工资是否另付（演示设置）",
    "month": "哪一个月的工资（选当月1日）",
    "kind": "这笔工资属于哪一种",
    "payroll_id": "已记录的应付工资",
    "driver_id": "司机",
    "vehicle_type": "车是谁的（演示设置）",
    "reference": "车次名称",
    "notes": "作业备注",
    "basis": "订单占的重量、工时或比例数",
    "method": "按什么比例分给订单",
    "service_date": "作业日期",
    "order_ids": "关联订单",
    "expected_version": "记录更新检查码",
    "work_order_id": "本次作业任务",
    "actual_quantity": "实际作业量",
    "actual_unit": "作业单位（片/小时等）",
    "position_id": "从哪里发货",
    "destination_id": "送到哪个仓库",
    "transfer_id": "仓库之间的发货记录",
    "user_id": "绑定岗位账号（可不填）",
}
CHOICES = {
    "payroll_complete": [("false", "还没核对或还没记全"), ("true", "有依据，已核对并记全")],
    "expenses_complete": [("false", "还没核对或还没记全"), ("true", "有依据，已核对并记全")],
    "cash_complete": [("false", "还没核对或还没记全"), ("true", "有依据，已核对并记全")],
    "base_unit": [("片", "片"), ("件", "件"), ("袋", "袋"), ("公斤", "公斤")],
    "area_basis": [
        ("declared", "厂家标注"),
        ("dimensions", "按长宽计算"),
        ("not_applicable", "不按面积销售"),
    ],
    "unit": [("piece", "按片/件（商品计量单位）"), ("sqm", "按平方米"), ("box", "按箱")],
    "pricing_unit": [("piece", "按片/件（商品计量单位）"), ("sqm", "按平方米"), ("box", "按箱")],
    "result": [("saleable", "完好，可以再卖"), ("damaged", "破损，不能再卖")],
    "channel": [("cash", "现金"), ("bank", "银行"), ("wechat", "微信人工登记")],
    "category": [
        ("transport", "运输"),
        ("rent", "房租"),
        ("fuel", "燃油"),
        ("repair", "维修"),
        ("other", "其他"),
    ],
    "status": [("confirmed", "已确认"), ("pending", "待确认")],
    "pay_type": [
        ("monthly", "月薪"),
        ("piece", "计件"),
        ("hourly", "时薪"),
        ("family_estimate", "家属参考估算"),
    ],
    "piece_policy": [("included", "已经算在工资里"), ("additional", "计件工资需要另付"), ("unknown", "待确认")],
    "kind": [("fixed", "固定工资"), ("additional", "需要另付的计件工资"), ("estimate", "参考估算")],
    "vehicle_type": [
        ("unknown", "待确认"),
        ("owned", "自有"),
        ("contractor", "外包"),
        ("driver_owned", "司机自带"),
    ],
    "method": [("weight", "重量"), ("manual", "自己填写比例数"), ("hours", "工时")],
}
SPECS = {
    "product.create": ("新增商品", "name sku base_unit quantity_step"),
    "packaging.create": (
        "设置每箱片数",
        "product_id pieces_per_box area_per_piece? area_basis length_mm? width_mm?",
    ),
    "price.set": ("设置销售价格", "product_id unit unit_price"),
    "warehouse.create": ("新增仓库", "name"),
    "supplier.create": ("新增供应商", "name"),
    "purchase.create": ("登记采购单", "supplier_id product_id quantity goods_amount"),
    "purchase.receive": (
        "确认本次收货",
        "purchase_id warehouse_id quantity batch_code color_code grade goods_amount freight_estimate unloading_amount",
    ),
    "purchase.adjust-cost": ("补记实际到货运费", "receipt_id actual_freight expected_version?"),
    "customer.create": ("新增客户", "name phone?"),
    "order.create": (
        "开订单",
        "customer_id product_id quantity unit_price pricing_unit demand_area? service_amount discount",
    ),
    "inventory.reserve": (
        "给客户留货",
        "line_id warehouse_id batch_id quantity expected_version?",
    ),
    "order.dispatch": ("确认出库", "order_id line_id quantity user_id? expected_version?"),
    "delivery.confirm": ("确认本次签收", "delivery_id quantity evidence expected_version?"),
    "delivery.damage": ("登记签前破损", "delivery_id quantity reason expected_version?"),
    "return.receive": ("收到退货，等待检查", "delivery_id quantity reason expected_version?"),
    "return.inspect": ("检查退货能否再卖", "return_id result expected_version?"),
    "return.credit": ("减掉退货金额", "return_id expected_version?"),
    "order.cancel": ("取消尚未供货的订单", "order_id reason expected_version?"),
    "cash-account.create": ("添加收付款账户", "name channel opening_balance"),
    "payment.receive": ("登记实际收款", "order_id account_id amount evidence"),
    "payment.refund": ("登记实际退款", "order_id account_id amount evidence reason"),
    "payment.transfer": ("登记内部转账", "from_account_id to_account_id amount evidence"),
    "expense.create": (
        "记一笔费用",
        "source_key category amount? status description advanced_by?",
    ),
    "expense.allocate": ("把费用分到订单", "expense_id order_id basis method"),
    "expense.pay": ("记录已付费用", "expense_id account_id amount evidence"),
    "worker.create": ("添加人员及工资约定", "name pay_type piece_policy user_id?"),
    "payroll.create": ("记一笔应付工资", "worker_id source_key month amount kind"),
    "payroll.allocate": ("把工资分到订单", "payroll_id order_id amount service_date"),
    "payroll.pay": ("记录已付工资", "payroll_id account_id amount evidence"),
    "work.report": (
        "记录本人干了多少活",
        "work_order_id actual_quantity actual_unit evidence expected_version?",
    ),
    "expense.confirm": ("补上待确认费用的金额", "expense_id amount expected_version?"),
    "supplier.pay": ("登记供应商实际付款", "purchase_id account_id amount evidence"),
    "inventory.transfer": ("仓库之间发货", "position_id destination_id quantity expected_version?"),
    "inventory.receive-transfer": ("仓库收到调来的货", "transfer_id quantity result expected_version?"),
    "period.review": ("核对本月资料", "payroll_complete expenses_complete cash_complete reason"),
    "period.close": ("封存这个月", "reason"),
    "trip.create": ("建立车次并派单", "driver_id vehicle_type reference order_ids notes?"),
}
REFERENCES = {
    "work_order_id": ("workforce", "WorkOrder"),
    "position_id": ("inventory", "StockPosition"),
    "destination_id": ("inventory", "Warehouse"),
    "transfer_id": ("inventory", "StockTransfer"),
    "product_id": ("catalog", "Product"),
    "supplier_id": ("purchasing", "Supplier"),
    "purchase_id": ("purchasing", "PurchaseOrder"),
    "receipt_id": ("purchasing", "Receipt"),
    "warehouse_id": ("inventory", "Warehouse"),
    "customer_id": ("sales", "Customer"),
    "order_id": ("sales", "SalesOrder"),
    "line_id": ("sales", "SalesOrderLine"),
    "batch_id": ("inventory", "PhysicalBatch"),
    "delivery_id": ("delivery", "Delivery"),
    "return_id": ("delivery", "ReturnRecord"),
    "account_id": ("finance", "CashAccount"),
    "from_account_id": ("finance", "CashAccount"),
    "to_account_id": ("finance", "CashAccount"),
    "expense_id": ("finance", "ExpenseSource"),
    "worker_id": ("workforce", "Worker"),
    "driver_id": ("workforce", "Worker"),
    "payroll_id": ("workforce", "PayrollPool"),
    "order_ids": ("sales", "SalesOrder"),
}
DEFAULTS = {
    "payroll_complete": "false",
    "expenses_complete": "false",
    "cash_complete": "false",
    "base_unit": "片",
    "quantity_step": "1",
    "area_basis": "declared",
    "unit": "piece",
    "pricing_unit": "piece",
    "grade": "优等",
    "freight_estimate": "0",
    "unloading_amount": "0",
    "service_amount": "0",
    "discount": "0",
    "opening_balance": "0",
    "status": "confirmed",
    "vehicle_type": "unknown",
    "piece_policy": "unknown",
    "kind": "fixed",
    "pay_type": "monthly",
}


def get_model(app: str, name: str) -> Any:
    """只定位已注册业务模型；未实现模型不伪造选项。"""
    try:
        return apps.get_model(app, name)
    except LookupError:
        return None


def label_object(obj: Any) -> str:
    """给选择项一个不含成本、工资的业务名称。"""
    model_name = obj._meta.model_name
    # 只显示业务识别信息，不把金额、成本或工资带入任何通用下拉。
    short_id = str(obj.pk)[:8]
    if model_name == "product":
        return f"{obj.name} · {obj.sku}"
    if model_name == "expensesource":
        description = obj.description or dict(transport="运输", rent="房租", fuel="燃油", repair="维修", other="其他费用").get(obj.category, "费用")
        return f"费用单 {obj.source_key} · {description}"
    if model_name == "payrollpool":
        return f"工资单 {obj.source_key} · {obj.worker.name} · {obj.month:%Y年%m月}"
    if model_name == "returnrecord":
        delivery = obj.delivery
        quantity = format(obj.quantity.normalize(), "f")
        return f"{delivery.order.number} · 退货{quantity}{delivery.line.product.base_unit} · {obj.business_date:%Y-%m-%d} · {short_id}"
    if model_name == "receipt":
        return f"{obj.purchase.supplier.name} · {obj.purchase.product.name} · 收货{obj.business_date:%Y-%m-%d} · {short_id}"
    if model_name == "purchaseorder":
        return f"{obj.supplier.name} · {obj.product.name} · 采购{timezone.localtime(obj.created_at):%Y-%m-%d} · {short_id}"
    if model_name == "stocktransfer":
        return f"{obj.source_position.warehouse.name} → {obj.destination.name} · {obj.source_position.layer.batch.product.name} · {obj.business_date:%Y-%m-%d} · {short_id}"
    if model_name == "physicalbatch":
        return f"{obj.product.name} · 色号{obj.color_code} · 批次{obj.batch_code} · {obj.grade}"
    if model_name == "salesorderline":
        return f"{obj.order.number} · {obj.product.name} · {format(obj.quantity.normalize(), 'f')}{obj.product.base_unit}"
    if model_name == "stockposition":
        state = {
            "saleable": "完好，可以再卖",
            "inspection": "先检查再卖",
            "in_transit": "送货途中",
            "transfer": "转仓途中",
        }.get(obj.state, "待核对")
        return f"{obj.warehouse.name} · {obj.layer.batch.product.name} · 色号{obj.layer.batch.color_code} · {state}"
    for field in ("name", "number", "reference", "batch_code", "sku"):
        value = getattr(obj, field, None)
        if value:
            return str(value)
    if obj._meta.model_name in ("delivery", "workorder"):
        return f"{obj.order.number} · {str(obj.pk)[:8]}"
    product = getattr(obj, "product", None)
    if product:
        return f"{product.name} · {str(obj.pk)[:8]}"
    return f"记录 {str(obj.pk)[:8]}"


class CommandForm(forms.Form):
    """命令ID保持到回执，错误后复用原表单；金额由后端核验。"""

    command_id = forms.UUIDField(widget=forms.HiddenInput)
    origin_store_id = forms.UUIDField(widget=forms.HiddenInput, required=False)
    business_date = forms.DateField(
        label="业务日期", widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})
    )

    def __init__(self, action: str, membership: Any, data: Any = None, initial: Any = None) -> None:
        values = {
            "command_id": str(uuid.uuid4()),
            "business_date": timezone.localdate(),
            **DEFAULTS,
            **(initial or {}),
            # 原门店只取已核验关系，不能被GET预填参数覆盖。
            "origin_store_id": str(membership.store_id),
        }
        super().__init__(data=data, initial=values)
        self.action = action
        self.membership = membership
        self.lookup_url = ""
        try:
            trace_id = uuid.UUID(str((data or {}).get("command_id", values["command_id"])))
            original_store = uuid.UUID(str((data or {}).get("origin_store_id") or membership.store_id))
            self.lookup_url = reverse("receipt-lookup", args=[trace_id]) + "?" + urlencode(
                {"store_id": str(original_store)}
            )
        except (ValueError, TypeError):
            pass
        for token in SPECS[action][1].split():
            name, optional = token.rstrip("?"), token.endswith("?")
            if (
                action == "purchase.receive"
                and membership.role == "warehouse"
                and name in ("goods_amount", "freight_estimate", "unloading_amount")
            ):
                continue
            label = ACTION_FIELD_LABELS.get(action, {}).get(name, LABELS.get(name, name))
            if name == "user_id":
                from apps.core.models import Membership

                users = Membership.objects.filter(
                    store=membership.store, is_active=True
                ).select_related("user")
                if action == "order.dispatch":
                    users = users.filter(role="driver")
                    label = "派给司机（可不填）"
                self.fields[name] = forms.ChoiceField(
                    label=label,
                    required=False,
                    choices=[("", "未绑定/未派司机")]
                    + [(str(row.user_id), row.user.get_username()) for row in users],
                )
            elif name in REFERENCES:
                model = get_model(*REFERENCES[name])
                queryset = model.objects.filter(store=membership.store) if model else []
                # 引用选项也按对象权限缩小；仓管不能在选择项中看到客户详情。
                if model and model._meta.model_name in (
                    "salesorder",
                    "salesorderline",
                    "delivery",
                    "customer",
                    "workorder",
                ):
                    from apps.web.views import scope_objects

                    queryset = scope_objects(queryset, membership)
                choices = [(str(obj.pk), label_object(obj)) for obj in queryset]
                if name != "order_ids":
                    choices = [("", "请选择")] + choices
                field_class = (
                    forms.MultipleChoiceField if name == "order_ids" else forms.ChoiceField
                )
                self.fields[name] = field_class(label=label, choices=choices, required=not optional)
            elif name in CHOICES:
                choices = (
                    [("saleable", "完好，可以再卖"), ("inspection", "先检查再卖")]
                    if action == "inventory.receive-transfer" and name == "result"
                    else CHOICES[name]
                )
                self.fields[name] = forms.ChoiceField(
                    label=label, choices=choices, required=not optional
                )
            else:
                attrs = (
                    {"inputmode": "decimal"}
                    if any(
                        key in name
                        for key in (
                            "amount",
                            "quantity",
                            "price",
                            "area",
                            "freight",
                            "basis",
                            "balance",
                            "step",
                            "mm",
                            "box",
                        )
                    )
                    else {}
                )
                widget: forms.Widget = (
                    forms.Textarea(attrs={"rows": 3})
                    if name in ("evidence", "notes", "description", "reason")
                    else forms.TextInput(attrs=attrs)
                )
                if name in ("month", "service_date"):
                    widget = forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})
                if name == "expected_version":
                    widget = forms.HiddenInput()
                self.fields[name] = forms.CharField(
                    label=label, required=not optional, widget=widget, max_length=1000
                )

        for name, field in self.fields.items():
            field.help_text = FIELD_HELP.get(name, "")

        self.packaging_data: dict[str, Any] = {}
        if action == "order.create":
            try:
                preview_date = date.fromisoformat(
                    str((data or {}).get("business_date", values["business_date"]))
                )
            except (ValueError, TypeError):
                preview_date = timezone.localdate()
            self.packaging_data["_business_date"] = preview_date.isoformat()
            Product = get_model("catalog", "Product")
            products = Product.objects.filter(store=membership.store).only("id", "base_unit")
            packs = effective_versions(
                get_model("catalog", "PackagingVersion"), membership, preview_date, products
            )
            for product in products:
                pack = packs.get(product.pk)
                self.packaging_data[str(product.pk)] = {
                    "base_unit": product.base_unit,
                    "pieces_per_box": pack.pieces_per_box if pack else None,
                    "area_per_piece": str(pack.area_per_piece)
                    if pack and pack.area_per_piece is not None
                    else None,
                }
        if action == "expense.allocate":
            self.fields["second_order_id"] = forms.ChoiceField(
                label="第二张订单（可不填）",
                required=False,
                choices=cast(forms.ChoiceField, self.fields["order_id"]).choices,
            )
            self.fields["second_basis"] = forms.CharField(
                label="第二张订单占的重量、工时或比例数",
                help_text=FIELD_HELP["second_basis"],
                required=False,
                widget=forms.TextInput(attrs={"inputmode": "decimal"}),
            )
        if action == "order.create":
            for index in (2, 3):
                for name in ("product_id", "quantity", "unit_price", "pricing_unit"):
                    import copy

                    field = copy.deepcopy(self.fields[name])
                    field.required = False
                    field.label = f"第{index}行 · {LABELS[name]}（整行可不填）"
                    self.fields[f"line{index}_{name}"] = field

    def clean_origin_store_id(self) -> uuid.UUID:
        """拒绝旧标签页改投新店；仅从未存在多店关系的旧客户端可省略原店。"""
        from apps.core.models import Membership

        original = self.cleaned_data.get("origin_store_id")
        if original is None:
            if Membership.objects.filter(user_id=self.membership.user_id).count() != 1:
                raise forms.ValidationError("请重新打开当前门店表单后填写；本次未保存。", code="store_required")
            return self.membership.store_id
        if original != self.membership.store_id:
            raise forms.ValidationError("门店已切换，请切回原门店或重新填写；本次未保存。", code="store_changed")
        return original

    def clean(self) -> dict:
        """可选商品行与第二个分摊对象必须整组填写，防止丢掉半行。"""
        cleaned = super().clean() or {}
        if self.action == "packaging.create":
            basis = cleaned.get("area_basis")
            if basis == "declared" and not cleaned.get("area_per_piece"):
                self.add_error("area_per_piece", "厂家标注需要填写每片面积。")
            if basis == "dimensions":
                for key in ("length_mm", "width_mm"):
                    if not cleaned.get(key):
                        self.add_error(key, "按长宽核验时必须填写此项。")
        if self.action == "expense.allocate":
            if bool(cleaned.get("second_order_id")) != bool(cleaned.get("second_basis")):
                raise forms.ValidationError("第二个分摊订单和依据数需要一起填写。")
        if self.action == "order.create":
            for index in (2, 3):
                keys = [f"line{index}_{name}" for name in ("product_id", "quantity", "unit_price")]
                if any(cleaned.get(key) for key in keys) and not all(
                    cleaned.get(key) for key in keys
                ):
                    raise forms.ValidationError(f"第{index}行需要同时填写商品、数量和单价。")
        return cleaned

    def payload(self) -> dict:
        """仅整理字段结构，业务金额和过账交给统一命令服务。"""
        result = {
            key: value
            for key, value in self.cleaned_data.items()
            if key not in ("command_id", "business_date", "origin_store_id") and value != ""
        }
        if self.action == "period.review":
            for name in ("payroll_complete", "expenses_complete", "cash_complete"):
                result[name] = result[name] == "true"
        if self.action == "order.dispatch" and "user_id" in result:
            result["driver_id"] = result.pop("user_id")
        if self.action == "expense.allocate":
            result["allocations"] = [
                {"order_id": result.pop("order_id"), "basis": result.pop("basis")}
            ]
            second_id, second_basis = (
                result.pop("second_order_id", None),
                result.pop("second_basis", None),
            )
            if second_id:
                result["allocations"].append({"order_id": second_id, "basis": second_basis})
        if self.action == "order.create":
            lines = [
                {
                    name: result.pop(name)
                    for name in ("product_id", "quantity", "unit_price", "pricing_unit")
                }
            ]
            if "demand_area" in result:
                lines[0]["demand_area"] = result.pop("demand_area")
            for index in (2, 3):
                row = {
                    name: result.pop(f"line{index}_{name}", None)
                    for name in ("product_id", "quantity", "unit_price", "pricing_unit")
                }
                if row["product_id"]:
                    row["pricing_unit"] = row["pricing_unit"] or "piece"
                    lines.append(row)
            result["lines"] = lines
        if self.action == "payroll.allocate":
            result["allocations"] = [
                {key: result.pop(key) for key in ("order_id", "amount", "service_date")}
            ]
        return result
