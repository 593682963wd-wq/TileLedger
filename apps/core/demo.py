"""职责：核验固定虚构双店店主及免登录环境边界。"""

from uuid import UUID

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from apps.core.models import Membership

DEMO_STORE_ID = UUID("00000000-0000-4000-8000-000000000001")
SEED_VERSION = "s01-five-roles-20261005-v1"
DEMO_SESSION_KEY = "demo_auto_login_user_id"
SECOND_DEMO_STORE_ID = UUID("00000000-0000-4000-8000-000000000002")
SECOND_SEED_VERSION = "s02-five-roles-20261022-v1"
DEMO_SEED_VERSIONS = {
    DEMO_STORE_ID: SEED_VERSION,
    SECOND_DEMO_STORE_ID: SECOND_SEED_VERSION,
}


def is_demo_entry_enabled() -> bool:
    """仅显式演示开关可授权免登录；非演示配置错误立即拒绝。"""
    enabled = bool(settings.DEMO_AUTO_LOGIN)
    if enabled and settings.APP_ENV != "demo":
        raise ImproperlyConfigured("免登录体验只允许在APP_ENV=demo的虚构演示环境开启。")
    return enabled


def get_demo_owner(store_id: UUID | str | None = DEMO_STORE_ID) -> Membership | None:
    """仅认领固定且完整初始化的虚构店；任何真实店关系均阻断自动授权。"""
    try:
        target_id = UUID(str(store_id))
    except (ValueError, TypeError):
        return None
    seed_version = DEMO_SEED_VERSIONS.get(target_id)
    if seed_version is None:
        return None
    membership = (
        Membership.objects.select_related("store", "user")
        .filter(
            store_id=target_id,
            store__is_demo=True,
            store__settings__seed_version=seed_version,
            role=Membership.Role.OWNER,
            is_active=True,
            user__username="demo-owner",
            user__is_active=True,
        )
        .first()
    )
    if membership is None:
        return None
    # 包括停用关系，避免同名账号曾绑定真实门店后被演示入口自动认领。
    if Membership.objects.filter(user_id=membership.user_id, store__is_demo=False).exists():
        return None
    return membership
