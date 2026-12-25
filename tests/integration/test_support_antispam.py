"""Защита формы поддержки от спама: honeypot, лимиты и SmartCaptcha."""

from __future__ import annotations

import json
from unittest.mock import Mock, patch

import pytest
from django.core.cache import cache
from django.test import Client, RequestFactory
from django.urls import reverse

from apps.core.context_processors import support_captcha
from apps.core.models import SupportMessage, SupportThread
from tests.support.factories import make_user

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def antispam_settings(settings):
    settings.SECURE_SSL_REDIRECT = False
    settings.YANDEX_SMARTCAPTCHA_SITE_KEY = ""
    settings.YANDEX_SMARTCAPTCHA_SECRET_KEY = ""
    cache.clear()
    with patch("apps.core.views.send_admin_support_notification"):
        yield


def guest_payload(**overrides: str) -> dict[str, str]:
    payload = {
        "message": "Здравствуйте, подскажите по турниру.",
        "guest_name": "Гость",
        "guest_contact": "guest@support.test",
    }
    payload.update(overrides)
    return payload


def test_honeypot_silently_drops_submission(client):
    response = client.post(
        reverse("feedback_submit"),
        guest_payload(guest_website="https://spam.example"),
    )

    assert response.status_code == 200
    assert response.json()["success"] is True
    assert not SupportMessage.objects.exists()
    assert not SupportThread.objects.exists()


def test_guest_session_rate_limit_blocks_fourth_message(client):
    assert client.post(reverse("feedback_submit"), guest_payload()).status_code == 200
    for index in range(2):
        response = client.post(
            reverse("feedback_submit"), {"message": f"Сообщение {index}"}
        )
        assert response.status_code == 200

    blocked = client.post(reverse("feedback_submit"), {"message": "Ещё одно"})

    assert blocked.status_code == 429
    assert "Слишком много сообщений" in blocked.json()["error"]
    assert SupportMessage.objects.count() == 3


def test_guest_ip_rate_limit_spans_new_sessions():
    clients = [Client() for _ in range(6)]
    responses = [
        item.post(reverse("feedback_submit"), guest_payload()).status_code
        for item in clients
    ]

    assert responses[:5] == [200] * 5
    assert responses[5] == 429


def test_captcha_disabled_by_default(client):
    response = client.post(reverse("feedback_submit"), guest_payload())

    assert response.status_code == 200
    assert SupportMessage.objects.count() == 1


def test_captcha_requires_token_for_first_guest_message(client, settings):
    settings.YANDEX_SMARTCAPTCHA_SITE_KEY = "site-key"
    settings.YANDEX_SMARTCAPTCHA_SECRET_KEY = "secret-key"

    response = client.post(reverse("feedback_submit"), guest_payload())

    assert response.status_code == 400
    assert response.json()["error"] == "Подтвердите, что вы не робот."
    assert not SupportMessage.objects.exists()


def test_captcha_token_is_validated_and_skipped_for_existing_thread(client, settings):
    settings.YANDEX_SMARTCAPTCHA_SITE_KEY = "site-key"
    settings.YANDEX_SMARTCAPTCHA_SECRET_KEY = "secret-key"
    ok_response = Mock(status_code=200)
    ok_response.json.return_value = {"status": "ok"}

    with patch(
        "apps.core.support_antispam.requests.post", return_value=ok_response
    ) as post:
        first = client.post(
            reverse("feedback_submit"),
            guest_payload(smart_token="token-123"),
        )
        second = client.post(
            reverse("feedback_submit"), {"message": "Дополнение к обращению"}
        )

    assert first.status_code == 200
    assert second.status_code == 200
    assert post.call_count == 1
    assert post.call_args.kwargs["data"] == {
        "secret": "secret-key",
        "token": "token-123",
        "ip": "127.0.0.1",
    }
    assert SupportMessage.objects.count() == 2


def test_captcha_rejects_failed_verification(client, settings):
    settings.YANDEX_SMARTCAPTCHA_SITE_KEY = "site-key"
    settings.YANDEX_SMARTCAPTCHA_SECRET_KEY = "secret-key"
    failed_response = Mock(status_code=200)
    failed_response.json.return_value = {
        "status": "failed",
        "message": "Invalid token",
    }

    with patch(
        "apps.core.support_antispam.requests.post", return_value=failed_response
    ):
        response = client.post(
            reverse("feedback_submit"),
            guest_payload(smart_token="bad-token"),
        )

    assert response.status_code == 400
    assert not SupportMessage.objects.exists()


def test_captcha_does_not_block_authenticated_users(client, settings):
    settings.YANDEX_SMARTCAPTCHA_SITE_KEY = "site-key"
    settings.YANDEX_SMARTCAPTCHA_SECRET_KEY = "secret-key"
    client.force_login(make_user(email="user@support.test"))

    response = client.post(
        reverse("feedback_submit"),
        json.dumps({"message": "Вопрос от пользователя"}),
        content_type="application/json",
    )

    assert response.status_code == 200
    assert SupportMessage.objects.count() == 1


def test_captcha_context_enabled_only_with_both_keys(settings):
    request = RequestFactory().get("/")
    settings.YANDEX_SMARTCAPTCHA_SITE_KEY = "site-key"
    settings.YANDEX_SMARTCAPTCHA_SECRET_KEY = ""

    assert support_captcha(request)["support_captcha_site_key"] == ""

    settings.YANDEX_SMARTCAPTCHA_SECRET_KEY = "secret-key"

    assert support_captcha(request)["support_captcha_site_key"] == "site-key"


def test_guest_widget_renders_captcha_and_honeypot_when_enabled(client, settings):
    """При заданных ключах шаблон подключает скрипт капчи, контейнер и honeypot."""
    settings.YANDEX_SMARTCAPTCHA_SITE_KEY = "site-key"
    settings.YANDEX_SMARTCAPTCHA_SECRET_KEY = "secret-key"

    response = client.get(reverse("home"))

    assert response.status_code == 200
    html = response.content.decode()
    assert 'id="feedback-captcha"' in html
    assert 'data-sitekey="site-key"' in html
    assert 'id="feedback-guest-website"' in html
    assert "smartcaptcha.cloud.yandex.ru/captcha.js" in html
