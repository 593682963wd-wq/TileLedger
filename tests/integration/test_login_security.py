"""验证真实登录入口的跨会话限流及恢复。"""

import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connections
from django.test import Client
from django.utils import timezone

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.integration]


@pytest.fixture(autouse=True)
def isolated_auth(settings):
    """仅在隔离测试中降低密码哈希成本，生产仍沿用Django安全算法。"""
    settings.DEMO_AUTO_LOGIN = False
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


def test_login_guessing_is_limited_across_sessions_and_forged_headers():
    """换浏览器、来源头或真实来源均不能绕过同一账号的短期限制。"""
    password = secrets.token_urlsafe(32)
    get_user_model().objects.create_user(username="throttle-owner", password=password)
    for attempt in range(5):
        response = Client().post(
            "/login/",
            {"username": "throttle-owner", "password": secrets.token_urlsafe(24)},
            REMOTE_ADDR=f"192.0.2.{attempt + 1}",
            HTTP_X_FORWARDED_FOR=f"198.51.100.{attempt}",
        )
        assert response.status_code == 200
    blocked_client = Client()
    blocked = blocked_client.post(
        "/login/",
        {"username": "throttle-owner", "password": password},
        REMOTE_ADDR="192.0.2.99",
        HTTP_X_FORWARDED_FOR="203.0.113.99",
    )
    assert blocked.status_code == 429
    assert 0 < int(blocked["Retry-After"]) <= 300
    assert "频繁" in blocked.content.decode()
    assert "_auth_user_id" not in blocked_client.session


def test_cooldown_recovery_and_success_clear_account_attempts():
    """冷却后恢复，正常登录解除账号累计且不跳往外站。"""
    from apps.core.models import LoginThrottle

    password = secrets.token_urlsafe(32)
    get_user_model().objects.create_user(username="recover-owner", password=password)
    client = Client()
    for _ in range(5):
        client.post("/login/", {"username": "recover-owner", "password": secrets.token_urlsafe(24)})
    LoginThrottle.objects.update(window_started=timezone.now() - timedelta(seconds=301))
    response = client.post(
        "/login/?next=https://redirect.invalid/",
        {
            "username": "recover-owner",
            "password": password,
        },
    )
    assert response.status_code == 302
    assert response["Location"] == "/"
    assert "_auth_user_id" in client.session
    assert LoginThrottle.objects.filter(attempts=0).count() == 1


def test_unknown_username_spray_cannot_bypass_peer_limit():
    """不断更换账号与伪造代理头也受真实连接来源总量限制。"""
    from apps.core.models import LoginThrottle

    for attempt in range(50):
        response = Client().post(
            "/login/",
            {
                "username": f"missing-{attempt}",
                "password": secrets.token_urlsafe(24),
            },
            HTTP_X_FORWARDED_FOR=f"192.0.2.{attempt}",
        )
        assert response.status_code == 200
    before = LoginThrottle.objects.count()
    for attempt in range(10):
        response = Client().post(
            "/login/", {"username": f"different-{attempt}", "password": secrets.token_urlsafe(24)}
        )
        assert response.status_code == 429
    assert LoginThrottle.objects.count() == before


@pytest.mark.concurrency
def test_parallel_login_attempts_share_database_limit():
    """两个真实连接争最后一个名额，只允许其中一个进行密码验证。"""
    for _ in range(4):
        Client().post(
            "/login/", {"username": "parallel-owner", "password": secrets.token_urlsafe(24)}
        )
    gate = Barrier(2)

    def submit() -> int:
        close_old_connections()
        try:
            gate.wait(timeout=10)
            return (
                Client()
                .post(
                    "/login/",
                    {
                        "username": "parallel-owner",
                        "password": secrets.token_urlsafe(24),
                    },
                )
                .status_code
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(submit) for _ in range(2)]
        assert sorted(future.result(timeout=30) for future in futures) == [200, 429]
