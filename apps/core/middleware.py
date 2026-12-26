"""职责：阻止私有账务响应被浏览器离线缓存。"""

from typing import Callable

from django.contrib.auth import login, logout
from django.http import HttpRequest, HttpResponse

from apps.core.demo import DEMO_SESSION_KEY, get_demo_owner, is_demo_entry_enabled


class DemoEntryMiddleware:
    """仅网页安全入口建立演示会话；每次业务请求都重新核验授权。"""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        setattr(request, "demo_auto_login", False)
        # 静态文件和健康探针不得为了体验入口创建会话或查询店主。
        if request.path.startswith("/static/") or request.path in {"/healthz", "/livez"}:
            return self.get_response(request)
        enabled = is_demo_entry_enabled()
        marker = request.session.get(DEMO_SESSION_KEY)
        if marker is not None:
            membership = (
                get_demo_owner(store_id=request.session.get("store_id")) if enabled else None
            )
            if (
                membership is not None
                and request.user.is_authenticated
                and str(request.user.pk) == marker == str(membership.user_id)
                and request.session.get("store_id") == str(membership.store_id)
            ):
                setattr(request, "demo_auto_login", True)
            else:
                logout(request)
                # 撤销当次请求不能再次自动赋权，包括POST/API及门店范围被篡改。
                setattr(request, "demo_entry_revoked", True)
        return self.get_response(request)

    def process_view(
        self,
        request: HttpRequest,
        view_func: Callable[..., HttpResponse],
        view_args: tuple,
        view_kwargs: dict,
    ) -> None:
        """只在真实网页GET/HEAD进入，匿名POST仍须已有正常登录与CSRF。"""
        if (
            view_func.__module__ != "apps.web.views"
            or view_func.__name__ == "logout_view"
            or request.method not in {"GET", "HEAD"}
            or getattr(request, "demo_entry_revoked", False)
            or request.user.is_authenticated
            or not is_demo_entry_enabled()
        ):
            return
        membership = get_demo_owner()
        if membership is None:
            return
        login(request, membership.user, backend="django.contrib.auth.backends.ModelBackend")
        request.session["store_id"] = str(membership.store_id)
        request.session[DEMO_SESSION_KEY] = str(membership.user_id)
        setattr(request, "demo_auto_login", True)


class PrivateResponseMiddleware:
    """私有页面及命令强制不缓存，静态样式仍可正常缓存。"""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        if not request.path.startswith("/static/"):
            response["Cache-Control"] = "no-store, private"
            response["Pragma"] = "no-cache"
            response["Vary"] = "Cookie"
        return response
