"""职责：用PostgreSQL限制登录猜测并允许冷却恢复。"""

import math
import unicodedata
from datetime import timedelta

from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone
from django.utils.crypto import salted_hmac

from apps.core.models import LoginThrottle

WINDOW_SECONDS = 300
ACCOUNT_ATTEMPTS = 5
PEER_ATTEMPTS = 50


def account_key(request: HttpRequest) -> str:
    """与认证表单一致归一化账号，大小写变体也共享限额。"""
    username = unicodedata.normalize("NFKC", request.POST.get("username", "").strip()).casefold()
    return salted_hmac("tileledger-login-account", username, algorithm="sha256").hexdigest()


def consume_login_attempt(request: HttpRequest) -> int:
    """先原子占用名额再验密码；超限返回等待秒数，伪造转发头不改变来源。"""
    peer_key = salted_hmac(
        "tileledger-login-peer", str(request.META.get("REMOTE_ADDR", "unknown")),
        algorithm="sha256",
    ).hexdigest()
    with transaction.atomic():
        rows = []
        # 所有请求固定先锁来源；来源超限后不再为随机账号创建新行。
        # 来源与账号使用独立HMAC命名空间，固定的两层锁顺序避免相互等待。
        for key, limit in ((peer_key, PEER_ATTEMPTS), (account_key(request), ACCOUNT_ATTEMPTS)):
            row, _ = LoginThrottle.objects.select_for_update().get_or_create(
                key=key, defaults={"window_started": timezone.now()},
            )
            now = timezone.now()
            remaining = WINDOW_SECONDS - (now - row.window_started).total_seconds()
            if remaining <= 0:
                row.attempts = 0
                row.window_started = now
            elif row.attempts >= limit:
                return math.ceil(remaining)
            rows.append(row)
        for row in rows:
            row.attempts += 1
            row.save(update_fields=["attempts", "window_started"])
    return 0


def clear_account_attempts(request: HttpRequest) -> None:
    """成功登录解除账号失败累计；来源总量仍限流，并分批清理过期摘要。"""
    LoginThrottle.objects.filter(key=account_key(request)).update(attempts=0)
    with transaction.atomic():
        # 正在重新计数的旧来源/账号可能已被登录事务锁住，清理必须跳过，
        # 不能反向等待这些行，否则会与来源→账号的登录锁顺序形成死锁。
        old_keys = list(LoginThrottle.objects.select_for_update(skip_locked=True).filter(
            window_started__lt=timezone.now() - timedelta(days=7),
        ).order_by("window_started").values_list("key", flat=True)[:100])
        LoginThrottle.objects.filter(key__in=old_keys).delete()
