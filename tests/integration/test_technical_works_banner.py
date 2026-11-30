"""Баннер технических работ на главной странице."""

from __future__ import annotations

import pytest
from django.test import Client
from django.urls import reverse

from apps.core.models import TechnicalWorksBanner
from apps.users.models import User

pytestmark = pytest.mark.django_db

BANNER_TEXT = (
    "Уважаемые пользователи, в данный момент мы улучшаем сайт для Вашего "
    "удобства! Вы можете продолжать пользоваться сайтом, но возможны небольшие "
    'технические сбои! Если вы увидели сообщение "Технические работы" - просто '
    "перезагрузите страницу через 1 минуту и всё заработает! Приносим извинения "
    "за временные неудобства!"
)


def test_banner_is_hidden_by_default(client: Client) -> None:
    """Пока переключатель не включён, баннера нет на главной."""
    assert TechnicalWorksBanner.load().is_enabled is False

    body = client.get(reverse("home"), secure=True).content.decode()

    assert 'class="technical-works-banner"' not in body
    assert BANNER_TEXT not in body


def test_banner_is_shown_when_enabled(client: Client) -> None:
    """Включённый в админке баннер появляется на главной с нужным текстом."""
    banner = TechnicalWorksBanner.load()
    banner.is_enabled = True
    banner.save()

    body = client.get(reverse("home"), secure=True).content.decode()

    assert 'class="technical-works-banner"' in body
    assert BANNER_TEXT in body


def test_banner_sits_right_below_navigation(client: Client) -> None:
    """Баннер выводится сразу после панели навигации, до основного контента."""
    banner = TechnicalWorksBanner.load()
    banner.is_enabled = True
    banner.save()

    body = client.get(reverse("home"), secure=True).content.decode()

    header_end = body.index("</header>")
    banner_start = body.index('class="technical-works-banner"')
    main_start = body.index("<main")
    assert header_end < banner_start < main_start


def test_enabled_banner_does_not_leak_to_other_pages(client: Client) -> None:
    """Баннер технических работ показывается только на главной."""
    banner = TechnicalWorksBanner.load()
    banner.is_enabled = True
    banner.save()

    body = client.get(reverse("pricing"), secure=True).content.decode()

    assert 'class="technical-works-banner"' not in body
    assert BANNER_TEXT not in body


def test_admin_can_toggle_banner(client: Client) -> None:
    """Переключатель доступен в админке «Ядро» и сразу меняет состояние."""
    admin = User.objects.create_superuser(
        email="maintenance-admin@test.local", password="password"
    )
    client.force_login(admin)
    banner = TechnicalWorksBanner.load()
    change_url = reverse("admin:core_technicalworksbanner_change", args=[banner.pk])

    core_section = client.get(reverse("admin:app_list", args=("core",)), secure=True)
    assert "Баннер технических работ" in core_section.content.decode()

    changelist = client.get(
        reverse("admin:core_technicalworksbanner_changelist"), secure=True
    )
    assert changelist.status_code == 302
    assert changelist.url == change_url

    saved = client.post(change_url, {"is_enabled": "on"}, secure=True)
    assert saved.status_code == 302
    banner.refresh_from_db()
    assert banner.is_enabled is True
