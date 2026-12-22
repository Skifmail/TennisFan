"""Интеграционные и модульные тесты учёта «Был на сайте» и отображения дат в профиле и админке."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from django.core.cache import cache
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone
from zoneinfo import ZoneInfo

from apps.users.middleware import is_eligible_activity_request
from apps.users.models import Player, SkillLevel, User
from apps.users.presence import (
    format_joined_date_ru,
    format_last_seen_ru,
    is_cron_busy_window,
    touch_user_last_seen,
    user_throttle_window_seconds,
)

pytestmark = pytest.mark.django_db

MSK = ZoneInfo("Europe/Moscow")


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    """Очищать кэш троттлинга перед каждым тестом."""
    cache.clear()


def test_stale_session_updates_last_seen_immediately_on_visit(client: Client) -> None:
    """При открытии сайта по старой сессии (вход 18.12) «Был на сайте» сразу становится сегодняшним."""
    old_login = timezone.now() - timedelta(days=4)
    joined_dt = datetime(2026, 2, 4, 12, 30, tzinfo=MSK)

    user = User.objects.create_user(
        email="active-session@example.test",
        first_name="Кирилл",
        last_name="Теннисов",
        is_staff=True,
        is_superuser=True,
    )
    User.objects.filter(pk=user.pk).update(
        date_joined=joined_dt,
        last_login=old_login,
        last_seen_at=old_login,
    )
    player = Player.objects.create(
        user=user,
        country="RU",
        city="Москва",
        skill_level=SkillLevel.EXPERIENCED,
        ntrp_level=Decimal("3.50"),
        is_verified=True,
    )

    # Имитируем открытую 4 дня назад сессию без повторного вызова login() сегодня
    client.force_login(user)
    User.objects.filter(pk=user.pk).update(
        date_joined=joined_dt,
        last_login=old_login,
        last_seen_at=old_login,
    )
    cache.clear()

    # 1. Заходим в свой публичный профиль — уже на первом ответе дата свежая
    profile_resp = client.get(reverse("profile", args=[player.pk]), secure=True)
    assert profile_resp.status_code == 200
    profile_html = profile_resp.content.decode("utf-8")

    user.refresh_from_db()
    assert user.last_seen_at is not None
    assert (timezone.now() - user.last_seen_at).total_seconds() < 15
    # last_login остаётся датой ввода пароля, а last_seen_at отражает реальный визит
    assert user.last_login == old_login

    assert "На платформе с" in profile_html
    assert "4 февраля 2026" in profile_html
    assert "Был на сайте" in profile_html
    assert "Сегодня в " in profile_html
    assert "онлайн" in profile_html

    # 2. В админке (список и карточка «Игроки») тоже отображается актуальный визит, а не старый last_login
    admin_card = client.get(
        reverse("admin:users_player_change", args=[player.pk]), secure=True
    )
    assert admin_card.status_code == 200
    card_html = admin_card.content.decode("utf-8")
    assert "На платформе с: 04.02.2026 12:30" in card_html
    today_str = timezone.localtime(user.last_seen_at).strftime("%d.%m.%Y %H:%M")
    assert "Был на сайте:" in card_html
    assert today_str in card_html
    assert "(онлайн)" in card_html

    admin_list = client.get(reverse("admin:users_player_changelist"), secure=True)
    assert admin_list.status_code == 200
    list_html = admin_list.content.decode("utf-8")
    assert "На платформе с 04.02.2026" in list_html
    assert f"был {today_str}" in list_html


def test_throttling_and_cron_window_deferral_protect_db() -> None:
    """Повторные клики внутри окна 7+ мин и минуты работы cron не выполняют UPDATE в БД."""
    user = User.objects.create_user(email="throttle-check@example.test")
    assert user.pk is not None
    window = user_throttle_window_seconds(user.pk)
    assert 420 <= window < 473

    # Спокойная минута (14-я минута, 25-я секунда — не пересекается ни с одним cron)
    t0 = datetime(2026, 12, 22, 14, 14, 25, tzinfo=MSK)
    assert not is_cron_busy_window(t0)

    # Первая фиксация проходит в БД
    assert touch_user_last_seen(user, now=t0) is True
    user.refresh_from_db()
    assert user.last_seen_at == t0

    # Через 2 минуты — короткое замыкание в памяти Python без обращения к БД
    t_2min = t0 + timedelta(minutes=2)
    assert touch_user_last_seen(user, now=t_2min) is False
    user.refresh_from_db()
    assert user.last_seen_at == t0

    # Через 8 минут (> window), но попадаем ровно в минуту cron (:25:10, кратно 5) -> откладывается!
    t_cron_minute = datetime(2026, 12, 22, 14, 25, 10, tzinfo=MSK)
    assert is_cron_busy_window(t_cron_minute)
    assert touch_user_last_seen(user, now=t_cron_minute) is False
    user.refresh_from_db()
    assert user.last_seen_at == t0

    # Также первые секунды любой минуты (:26:02 — старт минутного тика) откладываются
    t_tick_start = datetime(2026, 12, 22, 14, 26, 2, tzinfo=MSK)
    assert is_cron_busy_window(t_tick_start)
    assert touch_user_last_seen(user, now=t_tick_start) is False

    # Спокойное окно (:26:18 — не кратно 5 и после старта тика) -> обновляется!
    cache.clear()
    t_quiet = datetime(2026, 12, 22, 14, 26, 18, tzinfo=MSK)
    assert not is_cron_busy_window(t_quiet)
    assert touch_user_last_seen(user, now=t_quiet) is True
    user.refresh_from_db()
    assert user.last_seen_at == t_quiet

    # Но если пользователь вернулся спустя несколько дней, запись фиксируется сразу даже в :15 минуту
    cache.clear()
    t_days_later_cron = t_quiet + timedelta(days=3)
    t_days_later_cron = t_days_later_cron.replace(minute=15, second=12)
    assert is_cron_busy_window(t_days_later_cron)
    assert touch_user_last_seen(user, now=t_days_later_cron) is True
    user.refresh_from_db()
    assert user.last_seen_at == t_days_later_cron


def test_background_polling_and_static_requests_are_ignored(
    rf: RequestFactory,
) -> None:
    """Фоновые AJAX-опросы, статика и healthcheck не считаются визитом и не трогают БД."""
    assert is_eligible_activity_request(rf.get("/users/profile/")) is True
    assert is_eligible_activity_request(rf.get("/admin/users/player/")) is True
    assert is_eligible_activity_request(rf.get("/api/analytics/presence/")) is True

    # Фоновые и технические маршруты отсекаются
    assert is_eligible_activity_request(rf.get("/static/css/style.min.css")) is False
    assert is_eligible_activity_request(rf.get("/health/live/")) is False
    assert (
        is_eligible_activity_request(rf.get("/support/feedback/unread-count/")) is False
    )
    assert is_eligible_activity_request(rf.get("/api/cities/autocomplete/")) is False
    assert (
        is_eligible_activity_request(
            rf.get("/tournaments/", HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        )
        is False
    )
    assert (
        is_eligible_activity_request(
            rf.get("/tournaments/", HTTP_ACCEPT="application/json")
        )
        is False
    )


def test_russian_date_formatting_for_profile() -> None:
    """Форматирование дат «На платформе с» и «Был на сайте» корректно для сегодня, вчера и архива."""
    anchor = datetime(2026, 12, 22, 20, 45, tzinfo=MSK)

    assert format_joined_date_ru(datetime(2026, 2, 4, 10, 0, tzinfo=MSK)) == (
        "4 февраля 2026"
    )
    assert (
        format_last_seen_ru(datetime(2026, 12, 22, 20, 40, tzinfo=MSK), now=anchor)
        == "Сегодня в 20:40"
    )
    assert (
        format_last_seen_ru(datetime(2026, 12, 21, 19, 5, tzinfo=MSK), now=anchor)
        == "Вчера в 19:05"
    )
    assert (
        format_last_seen_ru(datetime(2026, 12, 18, 14, 30, tzinfo=MSK), now=anchor)
        == "18 декабря 2026 в 14:30"
    )
    assert format_last_seen_ru(None, now=anchor) == ""
