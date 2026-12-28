"""Блокировка входа действует на пару «IP + аккаунт», а не на весь сайт."""

from __future__ import annotations

import pytest
from axes.models import AccessAttempt
from django.conf import settings
from django.contrib.auth import authenticate
from django.test import Client, RequestFactory
from django.urls import reverse

from apps.core.client_ip import get_proxy_client_ip
from tests.support.factories import make_user

pytestmark = pytest.mark.django_db

PASSWORD = "Correct-horse-42"
PROXY_IP = "10.0.1.5"


def _login(email: str, password: str, client_ip: str) -> object | None:
    """Попробовать войти через прокси с адреса ``client_ip``."""
    request = RequestFactory().post(
        "/", REMOTE_ADDR=PROXY_IP, HTTP_X_FORWARDED_FOR=client_ip
    )
    return authenticate(request, username=email, password=password)


def _fail_until_locked(email: str, client_ip: str) -> None:
    """Исчерпать лимит неверных попыток."""
    for _ in range(settings.AXES_FAILURE_LIMIT):
        _login(email, "wrong", client_ip)


def _user(email: str) -> None:
    """Создать пользователя с известным паролем."""
    user = make_user(email=email)
    user.set_password(PASSWORD)
    user.save()


def test_failures_do_not_lock_other_accounts_or_addresses() -> None:
    """Чужие ошибки не закрывают вход другим людям и владельцу с другого IP."""
    _user("lock-victim@test.local")
    _user("lock-other@test.local")

    _fail_until_locked("lock-victim@test.local", "203.0.113.7")

    assert _login("lock-other@test.local", PASSWORD, "203.0.113.7") is not None
    assert _login("lock-victim@test.local", PASSWORD, "198.51.100.9") is not None


def test_same_pair_is_still_locked() -> None:
    """Подбор пароля к одному аккаунту с одного адреса блокируется."""
    _user("lock-victim@test.local")

    _fail_until_locked("lock-victim@test.local", "203.0.113.7")

    assert _login("lock-victim@test.local", PASSWORD, "203.0.113.7") is None


def test_admin_login_form_locks_after_limit(client: Client) -> None:
    """Настоящая форма входа считает неудачи по аккаунту и блокирует подбор."""
    _user("lock-victim@test.local")
    url = reverse("admin:login")
    headers = {"x-forwarded-for": "203.0.113.7"}

    for _ in range(settings.AXES_FAILURE_LIMIT):
        client.post(
            url,
            {"username": "lock-victim@test.local", "password": "wrong"},
            headers=headers,
            secure=True,
        )

    attempt = AccessAttempt.objects.get()
    assert attempt.username == "lock-victim@test.local"
    assert attempt.ip_address == "203.0.113.7"
    assert _login("lock-victim@test.local", PASSWORD, "203.0.113.7") is None


@pytest.mark.parametrize(
    ("forwarded", "expected"),
    [
        ("203.0.113.7", "203.0.113.7"),
        ("1.2.3.4, 203.0.113.7", "203.0.113.7"),
        ("1.2.3.4, мусор", PROXY_IP),
        ("", PROXY_IP),
    ],
)
def test_client_ip_uses_address_added_by_proxy(forwarded: str, expected: str) -> None:
    """Берётся последний адрес, добавленный прокси, а не присланный клиентом."""
    request = RequestFactory().get(
        "/", REMOTE_ADDR=PROXY_IP, HTTP_X_FORWARDED_FOR=forwarded
    )

    assert get_proxy_client_ip(request) == expected
