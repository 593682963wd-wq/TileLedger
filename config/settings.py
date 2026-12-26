"""职责：显式配置隔离运行与生产检查。"""

import os
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlparse

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent
APP_ENV = os.environ.get("APP_ENV", "demo")
LEDGER_MODE = os.environ.get("LEDGER_MODE", "demo")
if LEDGER_MODE not in {"demo", "blank"}:
    raise ImproperlyConfigured("LEDGER_MODE must be demo or blank.")


def setting(name: str, default: str = "") -> str:
    """Read explicit configuration, never a file from another installation."""
    return os.environ.get(name, default)


DEBUG = setting("DEBUG", "false").lower() == "true"
DEMO_AUTO_LOGIN = setting("DEMO_AUTO_LOGIN", "false").lower() == "true"
if DEMO_AUTO_LOGIN and (APP_ENV != "demo" or LEDGER_MODE != "demo"):
    raise ImproperlyConfigured("免登录体验只允许在APP_ENV=demo的虚构演示环境开启。")
IN_CONTAINER = os.environ.get("TILELEDGER_CONTAINER") == "1"
SECRET_KEY = Path("/keys/django").read_text() if IN_CONTAINER else setting("SECRET_KEY")
if not SECRET_KEY or (APP_ENV != "demo" and len(SECRET_KEY) < 50):
    raise ImproperlyConfigured("请先初始化隔离演示配置，生产必须设置独立SECRET_KEY。")
ALLOWED_HOSTS = [
    value.strip()
    for value in setting("ALLOWED_HOSTS", "localhost,127.0.0.1,[::1],testserver").split(",")
    if value.strip()
]
CSRF_TRUSTED_ORIGINS = [value for value in setting("CSRF_TRUSTED_ORIGINS").split(",") if value]
if IN_CONTAINER:
    DATABASE_URL = f"postgresql://ledger:{Path('/keys/database').read_text()}@db:5432/tileledger"
else:
    DATABASE_URL = setting("DATABASE_URL")
database = urlparse(DATABASE_URL)
if database.scheme not in {"postgres", "postgresql"} or not database.path.strip("/"):
    raise ImproperlyConfigured("DATABASE_URL须为独立PostgreSQL数据库连接配置。")
try:
    database_parameters = parse_qsl(
        database.query, keep_blank_values=True, strict_parsing=True, max_num_fields=10
    )
except ValueError as exc:
    raise ImproperlyConfigured("数据库连接参数格式无效。") from exc
database_tls = dict(database_parameters)
if len(database_tls) != len(database_parameters) or set(database_tls) - {
    "sslmode",
    "sslrootcert",
    "sslcert",
    "sslkey",
    "channel_binding",
}:
    raise ImproperlyConfigured("数据库连接仅支持不重复的TLS参数。")
if "sslmode" in database_tls and database_tls["sslmode"] not in {
    "disable",
    "allow",
    "prefer",
    "require",
    "verify-ca",
    "verify-full",
}:
    raise ImproperlyConfigured("数据库sslmode配置无效。")
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": unquote(database.path.lstrip("/")),
        "USER": unquote(database.username or ""),
        "PASSWORD": unquote(database.password or ""),
        "HOST": database.hostname or "127.0.0.1",
        "PORT": str(database.port or 5432),
        "CONN_MAX_AGE": 0,
        "OPTIONS": {"connect_timeout": 5, **database_tls},
        "TEST": {"NAME": setting("TEST_DATABASE_NAME", "test_tileledger")},
    }
}

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "apps.core",
]
# 完整交付固定模块清单，缺失模块应明确失败，不能悄悄隐藏功能。
for module in (
    "catalog",
    "purchasing",
    "inventory",
    "sales",
    "delivery",
    "finance",
    "workforce",
    "reporting",
    "web",
):
    INSTALLED_APPS.append(f"apps.{module}")

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.core.middleware.DemoEntryMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "apps.core.middleware.PrivateResponseMiddleware",
]
ROOT_URLCONF = "config.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ]
        },
    }
]
WSGI_APPLICATION = "config.wsgi.application"
LANGUAGE_CODE = "zh-hans"
TIME_ZONE = "Asia/Shanghai"
USE_I18N = True
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 12},
    }
]
LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/login/"
SESSION_COOKIE_NAME = "tileledger_session"
CSRF_COOKIE_NAME = "tileledger_csrf"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_AGE = 21600
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
CSRF_COOKIE_SAMESITE = "Lax"
X_FRAME_OPTIONS = "DENY"
SECURE_CONTENT_TYPE_NOSNIFF = True
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"] if (BASE_DIR / "static").exists() else []
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_ROOT = BASE_DIR / "media"
DATA_UPLOAD_MAX_MEMORY_SIZE = 65536
FILE_UPLOAD_MAX_MEMORY_SIZE = 5 * 1024 * 1024
APP_BIND = setting("APP_BIND", "127.0.0.1")
PORT = int(setting("PORT", "8000"))
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "INFO"},
}
if APP_ENV == "local" and (
    DEBUG or not ALLOWED_HOSTS or set(ALLOWED_HOSTS) - {"localhost", "127.0.0.1", "[::1]"}
):
    raise ImproperlyConfigured("Local mode requires loopback hosts and debug disabled.")
if APP_ENV not in {"demo", "local"}:
    if DEBUG or not ALLOWED_HOSTS or "*" in ALLOWED_HOSTS or "testserver" in ALLOWED_HOSTS:
        raise ImproperlyConfigured("生产必须关闭DEBUG并限定实际域名。")
    if not CSRF_TRUSTED_ORIGINS or any(
        not origin.startswith("https://") for origin in CSRF_TRUSTED_ORIGINS
    ):
        raise ImproperlyConfigured("生产须配置实际HTTPS来源。")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_SSL_REDIRECT = True
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = False
    # 预加载名单需域名负责人另行申请；保留HSTS，只豁免未加入名单的建议项。
    SILENCED_SYSTEM_CHECKS = ["security.W021"]
