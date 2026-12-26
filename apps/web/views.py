"""职责：角色安全的中文任务投影与统一过账表单。"""

from calendar import monthrange
from datetime import date, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from functools import wraps
from typing import Any, Callable, cast
from urllib.parse import urlencode
from uuid import UUID

from django.conf import settings
from django.contrib.auth import login, logout
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.models import User
from django.db.models import F, Q, Sum
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseForbidden,
    HttpResponseNotFound,
)
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from apps.catalog.calculations import cents
from apps.core.contracts import BusinessError
from apps.core.demo import DEMO_SESSION_KEY
from apps.core.models import AccountingPeriod, Membership
from apps.web.copy import ACTION_HELP, SHORT_HINTS
from apps.web.estimate import EstimateForm
from apps.web.forms import SPECS, CommandForm, get_model
from apps.web.insights import ShopInsights, build_insights
from apps.web.product_versions import effective_versions
from apps.web.workbench import build_workbench, filter_orders


class BusinessRequest(HttpRequest):
    """岗位闸门验证后携带明确门店关系及有效账号的请求类型。"""

    membership: Membership
    user: User


BusinessView = Callable[..., HttpResponse]

PRIVILEGED = ("owner", "finance")
NAV = [
    ("dashboard", "首页", "owner finance sales warehouse driver"),
    ("catalog", "商品", "owner finance sales warehouse"),
    ("estimate", "算砖", "owner finance sales warehouse"),
    ("orders", "订单", "owner finance sales"),
    ("warehouse", "仓库", "owner warehouse"),
    ("delivery", "送货", "owner warehouse driver"),
    ("finance", "费用", "owner finance"),
    ("reports", "报表", "owner finance"),
]
STATE = {
    "confirmed": "已确认",
    "ordered": "待收货",
    "in_transit": "送货途中",
    "delivered": "已签收",
    "complete": "已完成",
    "completed": "已完成",
    "saleable": "完好，能卖",
    "inspection": "退回，等检查",
    "damaged": "破损",
    "pending": "待确认",
    "returned": "已退回",
    "cancelled": "已取消",
    "transit": "送货途中",
    "transfer": "转仓途中",
    "received": "已收齐",
    "partial": "部分完成",
    "assigned": "已派工",
    "reported": "已报告",
}


def registry() -> dict:
    """按钮仅来自真实已注册业务服务。"""
    from apps.core.commands import command_registry

    return command_registry()


def scope_objects(queryset: Any, membership: Membership) -> Any:
    """查询端执行本人客户/任务范围，不能依靠模板隐藏。"""
    model = queryset.model._meta.model_name
    if membership.role == "sales":
        if model == "salesorder":
            return queryset.filter(created_by=membership.user)
        if model == "salesorderline":
            return queryset.filter(order__created_by=membership.user)
        if model == "delivery":
            return queryset.filter(order__created_by=membership.user)
        if model == "customer":
            # 与sales/access.py一致：本人创建客户，或本人已有订单关联客户。
            Order = get_model("sales", "SalesOrder")
            return queryset.filter(
                Q(created_by=membership.user)
                | Q(
                    pk__in=Order.objects.filter(
                        store=membership.store, created_by=membership.user
                    ).values("customer_id")
                )
            )
    if membership.role == "driver":
        if model == "delivery":
            return queryset.filter(driver=membership.user)
        if model == "workorder":
            return queryset.filter(worker__user=membership.user)
        return queryset.none()
    return queryset


def page_access(roles: tuple[str, ...]) -> Callable[[BusinessView], BusinessView]:
    """每请求重验活动门店关系与账号，不信任浏览器角色缓存。"""

    def decorate(view: BusinessView) -> BusinessView:
        @wraps(view)
        @never_cache
        def wrapped(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
            if not request.user.is_authenticated or not request.user.is_active:
                return redirect("login")
            memberships = Membership.objects.select_related("store").filter(
                user=request.user, is_active=True
            ).order_by("store__name", "store_id")
            store_key = request.session.get("store_id")
            try:
                store_id = UUID(store_key) if isinstance(store_key, str) else None
            except ValueError:
                store_id = None
            membership = memberships.filter(store_id=store_id).first() if store_id else None
            if membership is None:
                # 写请求不得因撤权或切店失效改投另一账本；仅保留从未多店的旧单店入口。
                safe_method = request.method in {"GET", "HEAD"}
                legacy_single_store = (
                    store_key is None
                    and Membership.objects.filter(user=request.user).count() == 1
                )
                if not safe_method and not legacy_single_store:
                    return HttpResponseForbidden("当前门店已失效，请重新选择门店后填写；本次未保存。")
                membership = memberships.first()
            if not membership or membership.role not in roles:
                return HttpResponseForbidden("你没有此页面的查看权限。")
            business_request = cast(BusinessRequest, request)
            business_request.membership = membership
            if request.session.get("store_id") != str(membership.store_id):
                request.session["store_id"] = str(membership.store_id)
            response = view(business_request, *args, **kwargs)
            response["Cache-Control"] = "no-store, private"
            return response

        return wrapped

    return decorate


@require_POST
@never_cache
def switch_store(request: HttpRequest) -> HttpResponse:
    """只切换有效授权门店；CSRF由中间件校验，跳转固定入口避免外部跳转。"""
    from apps.core.commands import get_membership
    from apps.core.models import CommandReceipt
    from apps.core.views import ensure_demo_store_access

    try:
        member = get_membership(request.user, request.POST.get("store_id"))
        ensure_demo_store_access(request, member.store_id)
    except BusinessError as exc:
        return HttpResponse(exc.message, status=exc.status)
    destination = reverse("dashboard")
    if "command_id" in request.POST:
        try:
            command_id = UUID(request.POST["command_id"])
        except (ValueError, TypeError):
            return HttpResponse("回执编号无效，请重新打开原记录。", status=422)
        receipt = CommandReceipt.objects.filter(
            store=member.store, actor_id=member.user_id, command_id=command_id, is_complete=True
        ).first()
        definition = registry().get(receipt.action) if receipt else None
        if definition is None or member.role not in definition[1]:
            return HttpResponseForbidden("记录不存在或你没有查看权限。")
        destination = reverse("receipt-lookup", args=[command_id]) + "?" + urlencode(
            {"store_id": str(member.store_id)}
        )
    request.session["store_id"] = str(member.store_id)
    return redirect(destination)


def query(membership: Membership, app: str, model: str) -> Any:
    """读取当前门店并应用对象范围；只供显式投影使用。"""
    cls = get_model(app, model)
    return scope_objects(cls.objects.filter(store=membership.store), membership) if cls else []


def actions(
    membership: Membership,
    names: list[str],
    initial: dict | None = None,
    *,
    display_labels: dict[str, str] | None = None,
) -> list:
    """用服务角色合同和允许字段生成实际动作链接。"""
    from urllib.parse import urlencode

    commands = registry()
    result = []
    for name in names:
        if name not in commands or name not in SPECS or membership.role not in commands[name][1]:
            continue
        values = dict(initial or {})
        if name == "order.dispatch" and values.get("order_id"):
            order = query(membership, "sales", "SalesOrder").filter(pk=values["order_id"]).first()
            if order:
                values["expected_version"] = order.version
        result.append(
            {
                "label": (display_labels or {}).get(name, SPECS[name][0]),
                "url": reverse("command-form", args=[name])
                + ("?" + urlencode(values) if values else ""),
            }
        )
    return result


def context(request: BusinessRequest, title: str, subtitle: str = "") -> dict:
    """共享上下文不含业务ORM对象、秘密或隐藏成本字段。"""
    member = request.membership
    month = timezone.localdate().replace(day=1)
    period = AccountingPeriod.objects.filter(store=member.store, month=month).first()
    store_choices = [
        {"id": str(row.store_id), "name": row.store.name,
         "role_label": row.get_role_display(), "is_current": row.store_id == member.store_id}
        for row in Membership.objects.select_related("store").filter(
            user=request.user, is_active=True
        ).order_by("store__name", "store_id")
    ]
    if getattr(request, "demo_auto_login", False):
        from apps.core.demo import get_demo_owner

        store_choices = [choice for choice in store_choices if get_demo_owner(store_id=str(choice["id"]))]
    return {
        "title": title,
        "subtitle": subtitle,
        "store_name": member.store.name,
        "current_store_id": str(member.store_id),
        "store_choices": store_choices,
        "is_demo": member.store.is_demo,
        "demo_auto_login": bool(getattr(request, "demo_auto_login", False)),
        "role_label": member.get_role_display(),
        "username": request.user.get_username(),
        "navigation": [
            {
                "url": reverse(name),
                "label": label,
                "active": bool(request.resolver_match and request.resolver_match.url_name == name),
            }
            for name, label, roles in NAV
            if member.role in roles.split()
        ],
        "needs_review": not member.store.is_demo and not member.store.settings.get("rules_confirmed"),
        "period_closed": bool(period and period.status == "closed"),
        "today": timezone.localdate(),
    }


def show(request: BusinessRequest, title: str, subtitle: str = "", **kwargs: Any) -> HttpResponse:
    """只把明确投影交给同一手机/平板模板。"""
    if kwargs.get("warnings"):
        kwargs["warnings"] = plain_warnings(kwargs["warnings"])
    return render(request, "web/page.html", {**context(request, title, subtitle), **kwargs})


def plain_warnings(warnings: list[str]) -> list[str]:
    """常见经营提醒换成白话；未识别提醒保留，不能因简化而丢失业务风险。"""
    replacements = {
        "工资来源池尚未确认完整，不能计算门店最终经营利润。": "这些日期的工资还没确认记全，暂时不能算清赚了多少。",
        "期间费用登记尚未确认完整。": "这些日期的费用还没确认记全，请先核对运费、房租等费用。",
        "存在金额待确认的费用来源，不能按零费用处理。": "有费用的金额还没核对清楚，不能当作没花钱。",
        "存在成本未确认的收货层。": "有一批收到的货还没核对清进货成本。",
        "存在在途、待检或破损待处理实物，请核对业务截止。": "还有正在送货、等检查或待处理的破损货，请核对这些日期的记录。",
        "原单金额经营试算，税处理未完成。": "这里按订单原金额计算，税费还没核对，不能当作最终到手的钱。",
        "订单贡献仅按已确认及已归属来源计算；未分摊费用和人工可能尚未完整。": "这张订单只扣了已确认、已分给它的成本、费用和工资，全店其他费用可能还没记齐。",
        "税处理尚未完成，不能作为税后净利润。": "税费还没核对，这里不能算税后赚了多少。",
    }
    return [replacements.get(warning, warning) for warning in warnings]


def chart_projection(insights: ShopInsights, *, compact: bool = False) -> dict[str, Any]:
    """把只读金额转成SVG坐标；坐标浮点仅用于绘图，显示与累计金额保留原字符串。"""
    trend = insights["trend"]
    rows = trend["days"]
    height, bottom, left = (86, 64, 8) if compact else (176, 150, 44)
    chart: dict[str, Any] = {
        **insights,
        "compact": compact,
        "height": height,
        "chart_days": [],
        "ticks": [],
        "recorded_days": sum(bool(row["has_events"]) for row in rows),
        "inventory_date": insights["inventory"]["as_of"][:16].replace("T", " "),
    }
    if rows:
        values = [
            amount for row in rows for amount in (Decimal(row["sales"]), Decimal(row["receipts"]))
        ]
        low, high = min(Decimal(0), *values), max(Decimal(0), *values)
        if low == high:
            high = Decimal(1)
        span = high - low
        # 例如3744元用0/1000/2000/3000/4000刻度；只改变图尺，不改原金额。
        target_step = span / 4
        base = Decimal(10) ** target_step.adjusted()
        tick_step = next(base * scale for scale in (1, 2, 5, 10) if base * scale >= target_step)
        tick_step = max(tick_step, Decimal("0.01"))
        high = (high / tick_step).to_integral_value(rounding=ROUND_CEILING) * tick_step
        low = (low / tick_step).to_integral_value(rounding=ROUND_FLOOR) * tick_step

        def y(value: Decimal) -> float:
            return 8 + float((high - value) / (high - low)) * (bottom - 8)

        zero = y(Decimal(0))
        chart["zero_y"] = f"{zero:.3f}"
        if not compact:
            tick_count = int((high - low) / tick_step)
            ticks = [high - tick_step * index for index in range(tick_count + 1)]
            for value in ticks:
                chart["ticks"].append(
                    {
                        "y": f"{y(value):.3f}",
                        "label": f"{value:,.0f}" if tick_step >= 1 else f"{value:,.2f}",
                    }
                )
        step = (350 - left) / len(rows)
        width = min(10 if compact else 11, step * 0.34)
        label_step = max(1, (len(rows) + 5) // 6)
        for index, row in enumerate(rows):
            centre = left + step * (index + 0.5)
            bars = []
            for offset, (key, amount) in enumerate(
                (("sales", row["sales"]), ("receipts", row["receipts"]))
            ):
                point = y(Decimal(amount))
                bars.append(
                    {
                        "series": key,
                        "x": f"{centre + (offset - 1) * width:.3f}",
                        "y": f"{min(point, zero):.3f}",
                        "width": f"{width:.3f}",
                        "height": f"{abs(point - zero):.3f}",
                    }
                )
            chart["chart_days"].append(
                {
                    **row,
                    "x": f"{centre:.3f}",
                    "label": row["date"][5:].replace("-", "/"),
                    # 最后一天必须显示；前一刻度须留足间距，避免手机上相邻日期重叠。
                    "show_label": index == len(rows) - 1 or (
                        index % label_step == 0 and len(rows) - 1 - index >= label_step
                    ),
                    "label_y": bottom + 17,
                    "bars": bars,
                }
            )
        chart["selected_day"] = chart["chart_days"][-1]
    inventory = insights["inventory"]
    if inventory["status"] == "ready":
        largest = max(
            (Decimal(item["quantity"]) for item in inventory["items"]), default=Decimal(0)
        )
        chart["stock_rows"] = [
            {
                **item,
                "width": f"{float(Decimal(item['quantity']) / largest * 100) if largest else 0:.3f}",
            }
            for item in inventory["items"]
        ]
    return chart


@never_cache
def login_view(request: HttpRequest) -> HttpResponse:
    """标准凭据登录；不接收任意外部跳转地址。"""
    if getattr(request, "demo_auto_login", False) and request.method in {"GET", "HEAD"}:
        return redirect("dashboard")
    from apps.web.auth_security import clear_account_attempts, consume_login_attempt

    form = AuthenticationForm(request, data=request.POST if request.method == "POST" else None)
    if request.method == "POST":
        retry_after = consume_login_attempt(request)
        if retry_after:
            response = render(
                request, "web/page.html",
                {"title": "登录门店", "login_form": AuthenticationForm(request),
                 "is_demo": settings.LEDGER_MODE == "demo", "demo_auto_login": False,
                 "warnings": ["登录尝试太频繁，请稍后再试。"]},
                status=429,
            )
            response["Retry-After"] = str(retry_after)
            return response
    if request.method == "POST" and form.is_valid():
        clear_account_attempts(request)
        request.session.pop(DEMO_SESSION_KEY, None)
        login(request, form.get_user())
        return redirect("dashboard")
    return render(
        request,
        "web/page.html",
        {"title": "登录门店", "login_form": form, "is_demo": settings.LEDGER_MODE == "demo", "demo_auto_login": False},
    )


@require_POST
@never_cache
def logout_view(request: HttpRequest) -> HttpResponse:
    """共享设备用CSRF保护的POST退出，并清除会话。"""
    logout(request)
    return redirect("login")


def _guided_setup(member: Membership) -> bool:
    """仅对空白初始化的门店展示建档引导。"""
    return member.store.settings.get("guided_setup") is True


def _first_steps(member: Membership) -> tuple[list[str], str, str]:
    """按本店和本人可用资料排序，缺前置资料时不把人引向空下拉框。"""
    normal = ["order.create", "customer.create", "purchase.create", "expense.create"]
    subtitle = "先查库存，再开订单。收到货款就记收款。"
    empty = "还没有订单。先查库存，再点“开订单”。"
    if not _guided_setup(member):
        return normal, subtitle, empty
    product = query(member, "catalog", "Product").exists()
    customer = query(member, "sales", "Customer").exists()
    steps: list[str] = []
    if not product:
        steps.append("product.create")
        subtitle = ("先录一款瓷砖，再添加客户开单。" if member.role == "owner"
                    else "请店主先录入瓷砖。你可以先添加客户。")
        empty = "本店还没有商品，添加后就能开单。"
    elif not customer:
        subtitle = "商品已备好，添加客户就能开单。"
        empty = "还没有订单。添加客户后，可从保存结果直接开单。"
    else:
        steps.append("order.create")
    steps.append("customer.create")
    if member.role == "owner":
        supplier = query(member, "purchasing", "Supplier").exists()
        if not supplier:
            steps.append("supplier.create")
        elif product:
            steps.append("purchase.create")
        if not query(member, "finance", "CashAccount").exists():
            steps.append("cash-account.create")
        else:
            steps.append("expense.create")
        if len(steps) < 4 and "product.create" not in steps:
            steps.append("product.create")
    return steps, subtitle, empty


@page_access(("owner", "finance", "sales", "warehouse", "driver"))
def dashboard(request: BusinessRequest) -> HttpResponse:
    """按岗位组织当前待办，虚构配置不能冒充真实店规。"""
    member = request.membership
    if member.role == "driver":
        return redirect("delivery")
    if member.role == "warehouse":
        return redirect("warehouse")
    dashboard_metrics, recent_orders = dashboard_summary(member)
    steps, subtitle, empty = _first_steps(member)
    tiles = [
        {
            "title": "先查货，再开单",
            "body": "先看能卖多少片、什么色号，再给客户开订单。",
            "url": reverse("catalog"),
            "label": "查看商品与库存",
        },
        {
            "title": "收钱和送到，分开记",
            "body": "收到钱就记收款，客户收到货再记签收。只发货还不算卖出。",
            "url": reverse("orders"),
            "label": "处理订单",
        },
    ]
    return show(
        request,
        "今日概览",
        subtitle,
        empty_orders=empty,
        tiles=tiles,
        is_dashboard=True,
        workbench=build_workbench(member),
        dashboard_metrics=dashboard_metrics,
        recent_orders=recent_orders,
        insights_chart=chart_projection(build_insights(member), compact=True),
        full_report_url=reverse("reports") if member.role in PRIVILEGED else reverse("orders"),
        full_report_label="看报表" if member.role in PRIVILEGED else "看订单",
        actions=actions(
            member,
            steps,
            display_labels={"purchase.create": "记进货", "expense.create": "记费用",
                            "supplier.create": "加供应商", "cash-account.create": "收款账户"},
        ),
    )


def dashboard_summary(member: Membership) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """按本店及经办范围投影已登记摘要；不查询成本或推断完整现金、利润。"""
    today = timezone.localdate()
    visible_orders = query(member, "sales", "SalesOrder")
    sales_events = query(member, "sales", "SalesEvent").filter(business_date=today)
    money_events = query(member, "finance", "MoneyEvent").filter(
        business_date=today, kind__in=["receipt", "refund"]
    )
    is_sales = member.role == "sales"
    if is_sales:
        # 事件模型本身没有经办字段，必须通过同一可见订单范围过滤。
        sales_events = sales_events.filter(order_id__in=visible_orders.values("pk"))
        money_events = money_events.filter(order_id__in=visible_orders.values("pk"))
    revenue = sales_events.aggregate(total=Sum("revenue"))["total"] or Decimal("0.00")
    net_received = money_events.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    available_pieces = query(member, "inventory", "StockPosition").filter(
        state="saleable",
        quantity__gt=0,
        layer__batch__product__store=member.store,
        layer__batch__product__base_unit="片",
    ).aggregate(total=Sum(F("quantity") - F("reserved_quantity")))["total"] or Decimal("0")
    orders_url = reverse("orders")
    metrics = [
        {
            "label": "我今天卖出" if is_sales else "今天卖出",
            "value": f"¥{revenue:.2f}",
            "hint": "签收后记销售，退货扣回。",
            "url": orders_url,
        },
        {
            "label": "我今天收款" if is_sales else "今天收款",
            "value": f"¥{net_received:.2f}",
            "hint": "已减退款，也包括预付款。",
            "url": orders_url,
        },
        {
            "label": "还能卖的瓷砖",
            "value": f"{number(available_pieces)}片",
            "hint": "已扣掉给客户留的砖。",
            "url": reverse("catalog"),
        },
        {
            "label": "我的订单" if is_sales else "订单记录",
            "value": f"{visible_orders.count()}单",
            "hint": "点开看送货、收款。",
            "url": orders_url,
        },
    ]
    recent_orders = [
        {
            "title": order.number,
            "body": f"{order.customer.name} · 订单金额 ¥{order.total_amount} · {order.business_date}",
            "url": reverse("order-detail", args=[order.pk]),
            "label": "看订单 / 记收款 / 打印",
            "status": STATE.get(order.status, "状态待核验"),
        }
        for order in visible_orders.select_related("customer").order_by("-created_at", "-pk")[:3]
    ]
    return metrics, recent_orders


def number(value: Decimal) -> str:
    """数量用普通小数展示，避免把60片写成6E+1。"""
    return format(value.normalize(), "f")


def quantity_display(amount: Decimal, packaging: Any, unit: str) -> str:
    """查货只换算数量；不参与金额和库存余额计算。"""
    plain = format(amount.normalize(), "f")
    if unit != "片" or not packaging:
        return f"{plain}{unit}" if unit != "片" else f"{plain}片 · 每箱片数、面积待核对"
    boxes, pieces = divmod(amount, Decimal(packaging.pieces_per_box))
    text = f"{int(boxes)}箱 {format(pieces.normalize(), 'f')}片 / {plain}片"
    if packaging.area_per_piece is not None:
        text += f" / {format((amount * packaging.area_per_piece).normalize(), 'f')}㎡"
    return text


@page_access(("owner", "finance", "sales", "warehouse"))
def catalog(request: BusinessRequest) -> HttpResponse:
    """库存按物理批次展示可售/保留/在途，不泄漏进价或价值。"""
    member = request.membership
    products = query(member, "catalog", "Product")
    if request.GET.get("q"):
        products = products.filter(
            Q(name__icontains=request.GET["q"]) | Q(sku__icontains=request.GET["q"])
        )
    today = timezone.localdate()
    packs = effective_versions(get_model("catalog", "PackagingVersion"), member, today, products)
    prices = (
        {} if member.role == "warehouse"
        else effective_versions(get_model("catalog", "PriceVersion"), member, today, products)
    )
    by_product: dict[UUID, list[Any]] = {}
    positions = (
        query(member, "inventory", "StockPosition")
        .filter(
            layer__batch__product_id__in=products.values("pk"),
            layer__store=member.store, layer__batch__store=member.store, warehouse__store=member.store,
            quantity__gt=0,
            state__in=["saleable", "inspection", "in_transit", "transfer", "damaged"],
        )
        .select_related("layer__batch", "warehouse")
        .only("state", "quantity", "reserved_quantity", "warehouse__name",
              "layer__batch__product_id", "layer__batch__batch_code",
              "layer__batch__color_code", "layer__batch__grade")
    )
    for position in positions:
        by_product.setdefault(position.layer.batch.product_id, []).append(position)
    records = []
    for product in products:
        packaging = packs.get(product.pk)
        lines = []
        for position in by_product.get(product.pk, []):
            available = position.quantity - position.reserved_quantity
            lines.append(
                {
                    "title": f"{position.warehouse.name} · 色号 {position.layer.batch.color_code} · {position.layer.batch.grade}",
                    "quantity": quantity_display(position.quantity, packaging, product.base_unit),
                    "detail": f"{STATE.get(position.state, '状态待核对')} · 给客户留了{number(position.reserved_quantity)}{product.base_unit} · 还能卖{number(available) if position.state == 'saleable' else 0}{product.base_unit} · 批次{position.layer.batch.batch_code}",
                }
            )
        price = prices.get(product.pk)
        price_text = (
            f"售价 ¥{number(price.unit_price)}/{dict(piece=product.base_unit, sqm='㎡', box='箱').get(price.unit, '单位待核对')}"
            if price and member.role != "warehouse"
            else ""
        )
        records.append(
            {
                "title": product.name,
                "eyebrow": product.sku,
                "details": lines,
                "body": f"{price_text + ' · ' if price_text else ''}按{product.base_unit}数货，每次可增加{number(product.quantity_step)}{product.base_unit}",
            }
        )
    return show(
        request,
        "查商品、看库存",
        "看清能卖多少、放在哪里；不同色号别混着发。",
        records=records,
        search=True,
        actions=actions(member, ["product.create", "price.set"]),
        more_actions=actions(member, ["packaging.create", "warehouse.create"]),
    )


@page_access(("owner", "finance", "sales"))
def orders(request: BusinessRequest) -> HttpResponse:
    """在岗位范围内搜索订单、处理待收款和待发货，不读成本明细。"""
    member = request.membership
    selected, progress, order_filter = filter_orders(
        member, request.GET.get("q", ""), request.GET.get("status", "all")
    )
    records = [
        {
            "title": order.number,
            "customer_name": order.customer.name,
            "eyebrow": STATE.get(order.status, "进行中"),
            "body": f"{order.customer.name} · 订单金额 ¥{order.total_amount} · {order.business_date}",
            "progress": progress[order.pk].progress,
            "receivable": (
                f"¥{progress[order.pk].receivable:.2f}" if progress[order.pk].receivable > 0 else ""
            ),
            "url": reverse("order-detail", args=[order.pk]),
            "label": "看订单 / 记收款 / 打印",
        }
        for order in selected
    ]
    return show(
        request,
        "订单与收款",
        "点开订单，查看送了多少货、收了多少钱。",
        records=records,
        order_filter=order_filter,
        actions=actions(member, ["order.create", "customer.create"]),
    )


@page_access(("owner", "finance", "sales"))
def order_detail(request: BusinessRequest, object_id: Any, customer_copy: bool = False) -> HttpResponse:
    """订单HTML、打印和数据上下文都遵守相同对象与字段权限。"""
    member = request.membership
    order = (
        query(member, "sales", "SalesOrder").filter(pk=object_id).select_related("customer").first()
    )
    if not order:
        return HttpResponseNotFound("订单不存在或你没有查看权限。")
    sold_lines = list(order.lines.select_related("product").order_by("created_at", "id"))
    quote = []
    gross = Decimal(0)
    for line in sold_lines:
        # 按原包装快照复算。按箱销售时数据库中的计价数量仅存六位，直接相乘会丢分。
        unit = {"piece": line.product.base_unit, "sqm": "㎡", "box": "箱"}[line.pricing_unit]
        count = line.quantity
        if line.pricing_unit == "box":
            count /= Decimal(line.packaging_snapshot["pieces_per_box"])
        elif line.pricing_unit == "sqm":
            count *= Decimal(line.packaging_snapshot["area_per_piece"])
        amount = cents(line.unit_price * count)
        gross += amount
        price = f"{line.unit_price:.2f}" if cents(line.unit_price) == line.unit_price else number(line.unit_price)
        quote.append({
            "name": line.product.name,
            "sku": line.product.sku,
            "quantity": f"{number(line.quantity)}{line.product.base_unit}",
            "rate": f"¥{price}/{unit}",
            "basis": (f"每箱{line.packaging_snapshot['pieces_per_box']}片" if line.pricing_unit == "box"
                      else f"每片{number(Decimal(line.packaging_snapshot['area_per_piece']))}㎡"
                      if line.pricing_unit == "sqm" else ""),
            "net": f"{line.net_amount:.2f}",
            "returned": f"{number(line.returned_quantity)}{line.product.base_unit}" if line.returned_quantity else "",
        })
    discount = gross + order.service_amount - order.total_amount
    customer_data = {
        "number": order.number, "name": order.customer.name, "date": order.business_date,
        "status": STATE.get(order.status, "状态待核对"),
        "cancelled": order.status in {"cancelled", "canceled"},
        "lines": quote, "goods": f"{gross:.2f}", "discount": f"{discount:.2f}",
        "service": f"{order.service_amount:.2f}", "total": f"{order.total_amount:.2f}",
        "store": member.store.name, "address": member.store.settings.get("store_address", ""),
        "brand": "TileLedger",
        "is_demo": member.store.is_demo, "order_url": reverse("order-detail", args=[order.pk]),
    }
    if customer_copy:
        # 顾客对账单单独投影，不把成本、内部备注、客户电话或菜单发给浏览器。
        return render(request, "web/customer_order.html", customer_data)
    lines = [
        {
            "title": line.product.name,
            "quantity": f"{number(line.quantity)}{line.product.base_unit}",
            "detail": f"{item['rate']} · 优惠后 ¥{line.net_amount} · 已收 {number(line.delivered_quantity)}{line.product.base_unit} · 退回 {number(line.returned_quantity)}{line.product.base_unit}",
            "actions": actions(
                member,
                ["inventory.reserve", "order.dispatch"],
                {
                    "order_id": str(order.pk),
                    "line_id": str(line.pk),
                    "expected_version": line.version,
                },
            ),
        }
        for line, item in zip(sold_lines, quote, strict=True)
    ]
    metrics = [
        {"label": "订单金额", "value": f"¥{order.total_amount}",
         "hint": f"商品 ¥{gross:.2f}，减优惠 ¥{discount:.2f}，加配送 ¥{order.service_amount:.2f}。"}
    ]
    detail_metrics = []
    from apps.reporting.selectors import order_summary

    summary = order_summary(member.store, order.pk)
    # 服务读模型即使包含成本，非授权上下文也不保留它。
    for key, label in [
        ("net_receipts", "收了多少货款"),
        ("receivable", "已签收待收款"),
        ("refundable", "还要退多少"),
    ]:
        if key in summary:
            metrics.append(
                {
                    "label": label,
                    "value": f"¥{summary[key]}",
                    "hint": "已减实际退款。"
                    if key == "net_receipts"
                    else "按已签收及退货金额计算。",
                }
            )
    for key, label in [("revenue", "已卖出金额（减退货）"), ("advance", "还没有供货的预收款")]:
        if key in summary:
            detail_metrics.append({"label": label, "value": f"¥{summary[key]}"})
    if member.role in PRIVILEGED:
        for key, label in [
            ("cost", "卖出商品的成本"),
            ("loss", "商品损失金额"),
            ("contribution", "扣掉已分费用后剩下"),
        ]:
            if key in summary:
                detail_metrics.append({"label": label, "value": f"¥{summary[key]}"})
    return show(
        request,
        order.number,
        " · ".join(filter(None, (order.customer.name, order.customer.phone, f"开单日期 {order.business_date}"))),
        customer_url=reverse("customer-order", args=[order.pk]),
        records=[{"title": "这单有哪些货", "details": lines}],
        metrics=metrics,
        detail_metrics=detail_metrics,
        detail_metrics_title=("看销售、预收款和成本明细" if member.role in PRIVILEGED else "看销售和预收款"),
        printable=True,
        warnings=summary.get("warnings", [])
        if member.role in PRIVILEGED
        else ["税处理尚未确认，请核对原单约定。"],
        actions=actions(
            member,
            ["payment.receive", "payment.refund", "order.cancel"],
            {"order_id": str(order.pk), "expected_version": order.version},
        ),
        note="给顾客看或打印时，请打开顾客对账单。",
    )


@page_access(("owner", "warehouse"))
def warehouse(request: BusinessRequest) -> HttpResponse:
    """仓管只看到拣发与实物任务，投影中无采购成本或客户资金。"""
    member = request.membership
    records = []
    for purchase in (
        query(member, "purchasing", "PurchaseOrder")
        .select_related("product")
        .exclude(status__in=["received", "completed"])
    ):
        records.append(
            {
                "title": f"待收货 · {purchase.product.name}",
                "body": f"买了{number(purchase.quantity)}{purchase.product.base_unit} · 已收到{number(purchase.received_quantity)}{purchase.product.base_unit}",
                "actions": actions(
                    member,
                    ["purchase.receive"],
                    {"purchase_id": str(purchase.pk), "expected_version": purchase.version},
                ),
            }
        )
    for line in query(member, "sales", "SalesOrderLine").select_related("product", "order").all():
        records.append(
            {
                "title": f"备货送货 · {line.order.number} · {line.product.name}",
                "body": f"订单要{number(line.quantity)}{line.product.base_unit} · 客户已收{number(line.delivered_quantity)}{line.product.base_unit}",
                "actions": actions(
                    member,
                    ["inventory.reserve", "order.dispatch"],
                    {
                        "order_id": str(line.order_id),
                        "line_id": str(line.pk),
                        "expected_version": line.version,
                    },
                ),
            }
        )
    for transfer in (
        query(member, "inventory", "StockTransfer")
        .select_related("destination")
        .exclude(status="completed")
    ):
        records.append(
            {
                "title": f"转仓收货 · {transfer.destination.name}",
                "body": f"发出{number(transfer.quantity)} · 已收{number(transfer.received_quantity)}",
                "actions": actions(
                    member,
                    ["inventory.receive-transfer"],
                    {"transfer_id": str(transfer.pk), "expected_version": transfer.version},
                ),
            }
        )
    for item in query(member, "delivery", "ReturnRecord").filter(status="inspection"):
        records.append(
            {
                "title": "退回的货，等检查",
                "body": f"{number(item.quantity)}片 · {item.reason}",
                "actions": actions(
                    member,
                    ["return.inspect"],
                    {"return_id": str(item.pk), "expected_version": item.version},
                ),
            }
        )
    return show(
        request,
        "仓库待办",
        "先核对数量和色号。货已发出，还要等客户签收。",
        records=records,
        actions=actions(
            member,
            [
                "purchase.receive",
                "return.receive",
                "return.inspect",
                "inventory.transfer",
                "inventory.receive-transfer",
            ],
        ),
    )


@page_access(("owner", "warehouse", "driver"))
def delivery(request: BusinessRequest) -> HttpResponse:
    """司机查询和按钮引用均限制自己被派的配送任务。"""
    member = request.membership
    records = []
    for item in (
        query(member, "delivery", "Delivery")
        .select_related("line__product", "order__customer")
        .order_by("-created_at")
    ):
        action_links = actions(
            member,
            ["delivery.confirm", "delivery.damage", "return.receive"],
            {"delivery_id": str(item.pk), "expected_version": item.version},
        )
        records.append(
            {
                "title": f"{item.order.number} · {item.line.product.name}",
                "eyebrow": STATE.get(item.status, "待核验"),
                "body": f"{item.order.customer.name} · {item.order.customer.phone}",
                "details": [
                    {
                        "quantity": f"装车{number(item.quantity)}{item.line.product.base_unit} · 客户已收{number(item.confirmed_quantity)}{item.line.product.base_unit} · 破损{number(item.damaged_quantity)}{item.line.product.base_unit}"
                    }
                ],
                "actions": action_links,
            }
        )
    for work in query(member, "workforce", "WorkOrder").select_related(
        "trip", "order__customer", "worker"
    ):
        records.append(
            {
                "title": f"干活记录 · {work.trip.reference} · {work.order.number}",
                "body": f"{work.order.customer.name} · {work.order.customer.phone} · {work.worker.name}",
                "eyebrow": "已记干活情况（签收、工资还要另记）"
                if work.status == "reported"
                else "等填写干活情况",
                "actions": actions(
                    member,
                    ["work.report"],
                    {"work_order_id": str(work.pk), "expected_version": work.version},
                )
                if work.status == "assigned"
                else [],
            }
        )
    return show(
        request,
        "我的送货任务" if member.role == "driver" else "送货、记签收",
        "客户收到多少就记多少；破损、退货分开记录。",
        records=records,
        note="司机只看到分给自己的任务。客户确实收到货后，再由有权限的人记录签收。",
    )


@page_access(PRIVILEGED)
def finance(request: BusinessRequest) -> HttpResponse:
    """财务来源/付款分轨展示；司机、仓管和销售访问直接403。"""
    member = request.membership
    records = []
    for account in query(member, "finance", "CashAccount"):
        records.append(
            {"title": account.name, "body": f"账上余额 ¥{account.balance}（按已登记的收付款计算）"}
        )
    for source in query(member, "finance", "ExpenseSource").order_by("-created_at"):
        records.append(
            {
                "title": f"费用 · {source.source_key}",
                "eyebrow": STATE.get(source.status, "待核验"),
                "body": f"{source.description} · 费用 {'金额待核对' if source.amount is None else '¥' + str(source.amount)} · 已付 ¥{source.paid_amount}",
                "actions": actions(
                    member,
                    (
                        ["expense.confirm"]
                        if source.status == "pending"
                        else (["expense.allocate"] if not source.allocations.exists() else [])
                        + (
                            ["expense.pay"]
                            if source.amount is not None and source.paid_amount < source.amount
                            else []
                        )
                    ),
                    {"expense_id": str(source.pk), "expected_version": source.version},
                ),
            }
        )
    for purchase in query(member, "purchasing", "PurchaseOrder").select_related(
        "product", "supplier"
    ):
        records.append(
            {
                "title": f"采购 · {purchase.supplier.name} · {purchase.product.name}",
                "body": f"约好的进货款 {'金额待核对' if purchase.goods_amount is None else '¥' + str(purchase.goods_amount)} · 已收到{number(purchase.received_quantity)}{purchase.product.base_unit}",
                "actions": actions(
                    member,
                    ["supplier.pay", "purchase.receive"],
                    {"purchase_id": str(purchase.pk), "expected_version": purchase.version},
                ),
            }
        )
        for receipt_row in purchase.receipts.all():
            records.append(
                {
                    "title": f"收货费用 · {purchase.product.name}",
                    "body": f"先估计的运费 ¥{receipt_row.freight_estimate} · 实际运费 {'金额待核对' if receipt_row.actual_freight is None else '¥' + str(receipt_row.actual_freight)}",
                    "actions": actions(
                        member,
                        ["purchase.adjust-cost"],
                        {
                            "receipt_id": str(receipt_row.pk),
                            "expected_version": receipt_row.version,
                        },
                    ),
                }
            )
    for pool in (
        query(member, "workforce", "PayrollPool").select_related("worker").order_by("-created_at")
    ):
        records.append(
            {
                "title": f"{'参考人工估算' if pool.kind == 'estimate' else '工资'} · {pool.worker.name}",
                "body": f"工资单 {pool.source_key} · ¥{pool.amount} · 已发 ¥{pool.paid_amount}"
                + (" · 只是估计，还不是确定要发的工资" if pool.kind == "estimate" else ""),
                "actions": actions(
                    member,
                    ["payroll.allocate"]
                    + (
                        ["payroll.pay"]
                        if pool.kind != "estimate" and pool.paid_amount < pool.amount
                        else []
                    ),
                    {"payroll_id": str(pool.pk), "expected_version": pool.version},
                ),
            }
        )
    return show(
        request,
        "记费用、发工资",
        "先记应该花多少，再记实际付了多少。",
        records=records,
        actions=actions(
            member,
            ["expense.create", "payroll.create", "payment.receive", "payment.refund"],
        ),
        more_actions=actions(
            member,
            [
                "payment.transfer",
                "purchase.create",
                "supplier.create",
                "cash-account.create",
                "worker.create",
                "trip.create",
            ],
        ),
        note=SHORT_HINTS["payroll"] + SHORT_HINTS["allocation"],
    )


@page_access(PRIVILEGED)
def reports(request: BusinessRequest) -> HttpResponse:
    """报表数字来自授权后端读模型，失败不能伪装为零利润。"""
    member = request.membership
    from apps.reporting.selectors import period_report

    try:
        quick_days = request.GET.get("days")
        default_start = timezone.localdate().replace(day=1)
        if quick_days in {"7", "30"}:
            default_start = timezone.localdate() - timedelta(days=int(quick_days) - 1)
        start = date.fromisoformat(request.GET.get("start", default_start.isoformat()))
        end = date.fromisoformat(request.GET.get("end", timezone.localdate().isoformat()))
        summary = period_report(member.store, start, end)
    except (ValueError, BusinessError) as exc:
        return show(
            request,
            "店里生意报表",
            warnings=[
                "日期填写不正确，请重新选择。" if isinstance(exc, ValueError) else str(exc),
                "这次没有生成报表，请按提示重新查询。",
            ],
            date_filter=True,
        )
    labels = {
        "net_sales": "卖出多少（减退货）",
        "sales": "卖出多少（减退货）",
        "cost": "卖出商品的成本",
        "loss": "商品损失",
        "net_received": "收了多少货款",
        "revenue": "卖出多少（减退货）",
        "contribution": "订单扣已分费用后剩下",
        "period_profit": "扣成本费用后剩下",
        "profit": "扣成本费用后剩下",
        "inventory_value": "月底库存金额",
        "payroll": "已记应付工资",
        "expenses": "已确认费用",
        "unallocated_payroll": "还没分给订单的工资",
        "unallocated_expenses": "还没分给订单的费用",
        "expense_total": "已确认费用合计",
        "payroll_total": "已记应付工资合计",
        "operating_profit": "扣成本费用后剩下",
        "customer_net_receipts": "收了多少货款",
        "unallocated": "还没分给订单的费用工资",
    }
    key_metrics = [
        ("revenue", "签收的销售减掉退货金额。"),
        ("customer_net_receipts", "收款减退款，也包括预付款。"),
        ("cost", "与已卖出商品对应的进货成本。"),
        ("operating_profit", "费用、工资记齐后才能算；还没核对税费。"),
    ]
    # 现有封存月报字段同样保留；只折叠次要数字，不另算账或覆盖快照。
    metrics = [
        {
            "label": labels[key],
            "value": f"¥{summary[key]}" if summary[key] is not None else "还不能算清",
            "hint": hint,
        }
        for key, hint in key_metrics
        if key in summary
    ]
    primary_keys = {key for key, _ in key_metrics}
    detail_metrics = [
        {"label": labels[key], "value": f"¥{value}" if value is not None else "还不能算清"}
        for key, value in summary.items()
        if key in labels and key not in primary_keys and not isinstance(value, (dict, list))
    ]
    return show(
        request,
        "店里生意报表",
        "看卖了多少、收了多少，再看费用和库存。",
        metrics=metrics,
        detail_metrics=detail_metrics,
        detail_metrics_title="看费用、工资和计算明细",
        insights_chart=chart_projection(build_insights(member, start, end)),
        note="按每笔业务实际发生的日期统计。收款可能是预付款，销售和收款不一定一样；税费还没核对。",
        date_filter=True,
        start=start,
        end=end,
        printable=True,
        warnings=summary.get("warnings", []),
        report_snapshot={
            "locked": summary.get("locked", False),
            "snapshot_at": summary.get("snapshot_at", ""),
        },
        actions=[]
        if summary.get("locked")
        else (
            actions(member, ["period.review"], {"business_date": end.isoformat()})
            + (
                actions(member, ["period.close"], {"business_date": end.isoformat()})
                if start.day == 1
                and start.year == end.year
                and start.month == end.month
                and end.day == monthrange(end.year, end.month)[1]
                and end < timezone.localdate().replace(day=1)
                else []
            )
        ),
    )


def safe_result(result: dict, role: str) -> dict:
    """非财务动作回执使用正向字段清单，不让业务新增成本键静默泄漏。"""
    if role in PRIVILEGED:
        return result
    allowed = {
        "id",
        "order_id",
        "line_id",
        "delivery_id",
        "return_id",
        "receipt_id",
        "product_id",
        "customer_id",
        "warehouse_id",
        "batch_id",
        "purchase_id",
        "version",
        "quantity",
        "status",
        "number",
        "confirmed_quantity",
        "damaged_quantity",
        "received_quantity",
        "reserved_quantity",
        "command_id",
    }
    return {
        key: value
        for key, value in result.items()
        if key in allowed and isinstance(value, (str, int, bool, type(None)))
    }


@page_access(("owner", "finance", "sales", "warehouse", "driver"))
def receipt_lookup(request: BusinessRequest, command_id: Any) -> HttpResponse:
    """中断后只读核验本人原动作，并按当前动作权限重新投影。"""
    from apps.core.commands import get_membership, public_result
    from apps.core.models import CommandReceipt
    from apps.core.views import ensure_demo_store_access

    member = request.membership
    try:
        receipt_member = get_membership(
            request.user, request.GET.get("store_id", str(member.store_id))
        )
        ensure_demo_store_access(request, receipt_member.store_id)
    except BusinessError:
        return HttpResponseForbidden("记录不存在或你没有查看权限。")
    record = CommandReceipt.objects.filter(
        store=receipt_member.store, actor=request.user, command_id=command_id, is_complete=True
    ).first()
    if not record:
        return show(
            request,
            "还没查到保存结果",
            warnings=["这笔可能还在保存，请保留下面的编号并稍后再查；先别重新记一遍，避免重复。"],
            note=f"查询编号：{command_id}",
        )
    command = registry().get(record.action)
    if not command or receipt_member.role not in command[1]:
        return HttpResponseForbidden("当前岗位无权查看此动作的回执。")
    if receipt_member.store_id != member.store_id:
        return show(
            request,
            "请切回原门店查看保存结果",
            warnings=["这笔记录不属于当前门店。先切回原门店，再查看保存结果，不要重新记账。"],
            receipt_store_switch={"id": str(receipt_member.store_id), "name": receipt_member.store.name,
                                  "command_id": str(command_id)},
            note=f"查询编号：{command_id}",
        )
    result = public_result(record.result, member.role)
    receipt = {
        "action_label": SPECS.get(record.action, ("原动作",))[0],
        "command_id": str(record.command_id),
        "business_date": record.business_date,
        "replayed": True,
        "fields": safe_result(result, member.role),
    }
    return show(request, "查看保存结果", receipt=receipt, note="这里只查看上次结果，不会再记一遍。")


@page_access(("owner", "finance", "sales", "warehouse", "driver"))
def command_form(request: BusinessRequest, action: str) -> HttpResponse:
    """普通中文表单调用同一事务命令服务；失败保留输入与幂等ID。"""
    member = request.membership
    commands = registry()
    if action not in commands or action not in SPECS:
        return HttpResponseNotFound("此操作暂未实现。")
    if member.role not in commands[action][1]:
        return HttpResponseForbidden("你没有此操作的权限。")
    active_form = CommandForm(
        action,
        member,
        data=request.POST if request.method == "POST" else None,
        initial=request.GET.dict(),
    )
    form: CommandForm | None = active_form
    receipt = None
    if request.method == "POST" and active_form.is_valid():
        from apps.core.commands import execute_command

        try:
            envelope = execute_command(
                request.user,
                member.store_id,
                action,
                active_form.cleaned_data["command_id"],
                active_form.cleaned_data["business_date"],
                active_form.payload(),
            )
            receipt = {
                "action_label": SPECS[action][0],
                "command_id": str(active_form.cleaned_data["command_id"]),
                "business_date": active_form.cleaned_data["business_date"],
                "replayed": envelope.get("replayed", False),
                "fields": safe_result(envelope.get("result", envelope), member.role),
            }
            result = envelope.get("result", {})
            if action in ("payment.receive", "payment.refund") and result.get("amount"):
                receipt["summary"] = f"这次已记 ¥{result['amount']}。收款、退款与卖出货物分别记录。"
            elif result.get("quantity"):
                receipt["summary"] = (
                    f"这次已记数量 {result['quantity']}；请回到库存或任务页查看结果。"
                )
            if result.get("number"):
                receipt["number"] = result["number"]
            next_steps = {
                "product.create": (["packaging.create", "price.set"], "product_id"),
                "supplier.create": (["purchase.create"], "supplier_id"),
                "purchase.create": (["purchase.receive"], "purchase_id"),
                "customer.create": (["order.create"], "customer_id"),
                "order.dispatch": (["delivery.confirm", "delivery.damage"], "delivery_id"),
                "return.receive": (["return.inspect"], "return_id"),
                "return.inspect": (["return.credit"], "return_id"),
                "expense.create": (
                    ["expense.confirm"]
                    if result.get("status") == "pending"
                    else ["expense.allocate", "expense.pay"],
                    "expense_id",
                ),
                "payroll.create": (
                    ["payroll.allocate"]
                    + (["payroll.pay"] if result.get("kind") != "estimate" else []),
                    "payroll_id",
                ),
            }
            if action in next_steps and result.get("id"):
                next_actions, ref = next_steps[action]
                receipt["next_actions"] = actions(
                    member,
                    next_actions,
                    {
                        ref: result["id"],
                        **(
                            {"expected_version": result["version"]} if result.get("version") else {}
                        ),
                    },
                )
            if _guided_setup(member) and action == "product.create":
                target = ("order.create" if query(member, "sales", "Customer").exists()
                          else "customer.create")
                initial = {"product_id": result["id"]} if target == "order.create" else {}
                receipt["next_actions"] = actions(member, [target], initial) + receipt.get("next_actions", [])
            if _guided_setup(member) and action in ("customer.create", "supplier.create"):
                if not query(member, "catalog", "Product").exists():
                    receipt["next_actions"] = actions(member, ["product.create"])
                    if not receipt["next_actions"]:
                        receipt["summary"] = "客户已保存。请店主添加商品后再开订单。"
            if _guided_setup(member) and action == "cash-account.create" and result.get("id"):
                if query(member, "sales", "SalesOrder").exists():
                    receipt["next_actions"] = actions(
                        member, ["payment.receive"], {"account_id": result["id"]}
                    )
            if action == "order.create" and result.get("order_id"):
                receipt["next_actions"] = [
                    {
                        "label": "看订单、记收款",
                        "url": reverse("order-detail", args=[result["order_id"]]),
                    }
                ]
            if action in ("payment.receive", "payment.refund"):
                order_id = result.get("order_id") or active_form.cleaned_data.get("order_id")
                receipt["next_actions"] = [
                    {
                        "label": "回订单看收了多少、还要收多少",
                        "url": reverse("order-detail", args=[order_id]),
                    }
                ]
            # 已确认后给新命令ID；浏览器刷新旧POST依然被服务幂等保护。
            form = None
        except BusinessError as exc:
            active_form.add_error(None, exc.message)
    title = SPECS[action][0]
    command_hint = "断网时先留在这页，恢复后查看保存结果；别重新记同一笔。"
    if action == "period.review":
        command_hint = "请先对照工资单、费用单、收付款和以前的余额逐项核对。确实记全了再选择“已记全”，并写下核对依据；这一步不会自动补钱或补记录。"
    if action == "period.close":
        command_hint = "只能封存已经结束的月份，日期填那个月的最后一天。先核对工资、费用及未送完、待检查的货；封存后这个月不能再记账。"
    missing: list[str] = []
    if form and _guided_setup(member) and request.method == "GET":
        for field, target in (("product_id", "product.create"), ("customer_id", "customer.create"),
                              ("warehouse_id", "warehouse.create"), ("supplier_id", "supplier.create"),
                              ("account_id", "cash-account.create")):
            option = form.fields.get(field)
            if option and option.required and not any(value for value, _ in getattr(option, "choices", [])):
                missing.append(target)
    setup_actions = actions(member, missing)
    if missing:
        form = None
        command_hint = ("请先补齐本店资料，再回到这里填写。" if setup_actions
                        else "请店主先补齐本店资料，再回到这里填写。")
    response = show(
        request,
        title,
        ACTION_HELP.get(action, "填写后点“保存”，成功后会显示“已记好”。"),
        command_form=form,
        actions=setup_actions,
        missing_labels=[SPECS[key][0].removeprefix("新增").removeprefix("添加") for key in missing],
        action_help=ACTION_HELP.get(action, ""),
        command_fields=[field for field in form if not field.name.startswith(("line2_", "line3_"))]
        if form
        else [],
        extra_fields=[field for field in form if field.name.startswith(("line2_", "line3_"))]
        if form
        else [],
        extra_field_errors=bool(
            form
            and form.errors
            and any(
                request.POST.get(name)
                for name in request.POST
                if name.startswith(("line2_", "line3_")) and not name.endswith("pricing_unit")
            )
        ),
        receipt=receipt,
        note=command_hint,
    )
    if form and any(
        form.has_error("origin_store_id", code=code)
        for code in ("store_required", "store_changed", "invalid")
    ):
        response.status_code = 409
    return response


@page_access(("owner", "finance", "sales", "warehouse"))
def estimate(request: BusinessRequest) -> HttpResponse:
    """按单片和整箱分别计算，不更改库存。"""
    defaults = {name: field.initial for name, field in EstimateForm.base_fields.items()}
    form = EstimateForm(request.GET or defaults)
    result = form.estimate() if form.is_valid() else None
    return show(request, "瓷砖用量计算", "按片向上取整，再按箱规换算。计算不会改动库存。",
                estimator=form, estimate=result)
