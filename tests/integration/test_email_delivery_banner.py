"""Баннер о проблемах с доставкой писем на главной и странице регистрации."""

from __future__ import annotations

import pytest
from django.test import Client
from django.urls import reverse

from apps.core.models import EmailDeliveryBanner
from apps.users.models import User

pytestmark = pytest.mark.django_db

DEFAULT_MESSAGE = EmailDeliveryBanner.DEFAULT_MESSAGE


def test_banner_is_hidden_by_default_on_home_and_registration(client: Client) -> None:
    """Пока переключатель не включён, баннера нет на главной и регистрации."""
    assert EmailDeliveryBanner.load().is_enabled is False

    home_body = client.get(reverse("home"), secure=True).content.decode()
    auth_body = client.get(
        reverse("auth") + "?mode=register", secure=True
    ).content.decode()

    assert 'class="email-delivery-banner"' not in home_body
    assert 'class="email-delivery-banner"' not in auth_body
    assert DEFAULT_MESSAGE not in home_body
    assert DEFAULT_MESSAGE not in auth_body


def test_banner_is_shown_when_enabled_on_home_and_registration(
    client: Client,
) -> None:
    """Включённый в админке баннер появляется на главной и странице регистрации."""
    banner = EmailDeliveryBanner.load()
    banner.is_enabled = True
    banner.save()

    home_body = client.get(reverse("home"), secure=True).content.decode()
    auth_body = client.get(
        reverse("auth") + "?mode=register", secure=True
    ).content.decode()

    assert 'class="email-delivery-banner"' in home_body
    assert 'class="email-delivery-banner"' in auth_body
    assert DEFAULT_MESSAGE in home_body
    assert DEFAULT_MESSAGE in auth_body


def test_banner_sits_right_below_navigation_on_both_pages(client: Client) -> None:
    """Баннер выводится сразу после панели навигации, до основного контента."""
    banner = EmailDeliveryBanner.load()
    banner.is_enabled = True
    banner.save()

    for url in (reverse("home"), reverse("auth") + "?mode=register"):
        body = client.get(url, secure=True).content.decode()
        header_end = body.index("</header>")
        banner_start = body.index('class="email-delivery-banner"')
        main_start = body.index("<main")
        assert header_end < banner_start < main_start


def test_banner_text_is_editable(client: Client) -> None:
    """Изменённый текст баннера показывается пользователям на обеих страницах."""
    banner = EmailDeliveryBanner.load()
    banner.is_enabled = True
    banner.message = "Отправка писем временно ограничена."
    banner.save()

    for url in (reverse("home"), reverse("auth") + "?mode=register"):
        body = client.get(url, secure=True).content.decode()
        assert "Отправка писем временно ограничена." in body
        assert DEFAULT_MESSAGE not in body


def test_enabled_banner_does_not_leak_to_other_pages(client: Client) -> None:
    """Баннер о письмах показывается только на главной и странице регистрации."""
    banner = EmailDeliveryBanner.load()
    banner.is_enabled = True
    banner.save()

    body = client.get(reverse("pricing"), secure=True).content.decode()

    assert 'class="email-delivery-banner"' not in body
    assert DEFAULT_MESSAGE not in body


def test_admin_can_toggle_and_edit_banner(client: Client) -> None:
    """Переключатель и текст баннера доступны в админке «Ядро»."""
    admin = User.objects.create_superuser(
        email="email-banner-admin@test.local", password="password"
    )
    client.force_login(admin)
    banner = EmailDeliveryBanner.load()
    change_url = reverse("admin:core_emaildeliverybanner_change", args=[banner.pk])

    core_section = client.get(reverse("admin:app_list", args=("core",)), secure=True)
    assert "Баннер проблем с доставкой писем" in core_section.content.decode()

    changelist = client.get(
        reverse("admin:core_emaildeliverybanner_changelist"), secure=True
    )
    assert changelist.status_code == 302
    assert changelist.url == change_url

    saved = client.post(
        change_url,
        {
            "is_enabled": "on",
            "message": "Письма временно не отправляются. Приносим извинения.",
        },
        secure=True,
    )
    assert saved.status_code == 302
    banner.refresh_from_db()
    assert banner.is_enabled is True
    assert banner.message == "Письма временно не отправляются. Приносим извинения."

    body = client.get(reverse("home"), secure=True).content.decode()
    assert "Письма временно не отправляются. Приносим извинения." in body
