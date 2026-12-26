"""职责：注册门店共同模块。"""

from django.apps import AppConfig


class CoreConfig(AppConfig):
    """共同模块配置。"""

    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.core"
