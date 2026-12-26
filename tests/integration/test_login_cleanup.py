"""验证登录限流清理不会等待正在重用的旧记录。"""

import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, connections
from django.db.models.query import QuerySet
from django.test import Client, RequestFactory
from django.utils import timezone

from apps.core.models import LoginThrottle
from apps.web.auth_security import account_key, consume_login_attempt

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.integration,
    pytest.mark.concurrency,
]


def test_login_cleanup_skips_locked_peer_and_removes_other_expired_rows(
    settings, monkeypatch
) -> None:
    """两个真实登录交叉执行时，清理跳过已锁来源，旧窗口仍能安全重建。"""
    settings.DEMO_AUTO_LOGIN = False
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    password = secrets.token_urlsafe(32)
    for username in ("reusing-old-peer", "cleaning-old-rows"):
        get_user_model().objects.create_user(username=username, password=password)

    peer_address = "192.0.2.7"
    requests = RequestFactory()
    request = requests.post("/login/", {"username": "reusing-old-peer"}, REMOTE_ADDR=peer_address)
    old_account_key = account_key(request)
    unrelated_key = account_key(requests.post("/login/", {"username": "expired-unused"}))
    assert consume_login_attempt(request) == 0
    peer_key = LoginThrottle.objects.exclude(key=old_account_key).get().key
    old_window = timezone.now() - timedelta(days=8)
    LoginThrottle.objects.filter(key=old_account_key).update(
        attempts=3, window_started=old_window - timedelta(seconds=1)
    )
    LoginThrottle.objects.filter(key=peer_key).update(attempts=4, window_started=old_window)
    LoginThrottle.objects.create(key=unrelated_key, attempts=2, window_started=old_window)

    peer_locked = Event()
    release_login = Event()
    original_get_or_create = QuerySet.get_or_create

    def pause_after_peer_lock(queryset, *args, **kwargs):
        """仅在真实SELECT FOR UPDATE返回后暂停，确保另一连接遇到已锁行。"""
        result = original_get_or_create(queryset, *args, **kwargs)
        if queryset.model is LoginThrottle and kwargs.get("key") == peer_key:
            peer_locked.set()
            assert release_login.wait(timeout=20), "主线程未释放登录来源锁"
        return result

    monkeypatch.setattr(QuerySet, "get_or_create", pause_after_peer_lock)

    def login(username: str, address: str) -> tuple[int, bool, int]:
        """每个线程独占真实数据库连接，并在任何失败路径关闭连接。"""
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                backend_id = cursor.fetchone()[0]
            client = Client()
            response = client.post(
                "/login/", {"username": username, "password": password}, REMOTE_ADDR=address
            )
            return response.status_code, "_auth_user_id" in client.session, backend_id
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        reusing = pool.submit(login, "reusing-old-peer", peer_address)
        try:
            assert peer_locked.wait(timeout=10), "登录未取得预期来源行锁"
            cleaning = pool.submit(login, "cleaning-old-rows", "192.0.2.9")
            # 清理必须在来源锁仍被占用时完成；事件控制顺序，无随机sleep。
            cleanup_status, cleanup_authenticated, cleanup_backend = cleaning.result(timeout=10)
            assert (cleanup_status, cleanup_authenticated) == (302, True)
            peer = LoginThrottle.objects.get(key=peer_key)
            assert (peer.attempts, peer.window_started) == (4, old_window)
            assert not LoginThrottle.objects.filter(
                key__in=[old_account_key, unrelated_key]
            ).exists()
        finally:
            # 回归失败也先放锁，再等待线程退出，避免测试留下阻塞事务。
            release_login.set()
        login_status, login_authenticated, login_backend = reusing.result(timeout=10)

    assert login_backend != cleanup_backend
    assert (login_status, login_authenticated) == (302, True)
    peer = LoginThrottle.objects.get(key=peer_key)
    assert peer.attempts == 1
    assert peer.window_started > old_window
    assert LoginThrottle.objects.get(key=old_account_key).attempts == 0
