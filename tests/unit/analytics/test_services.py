"""Юнит-тесты сервисов аналитики: периоды, онлайн, топы и дневные срезы."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.analytics import services
from apps.analytics.models import (
    AnalyticsEvent,
    DailyStat,
    DeviceKind,
    PageView,
    Presence,
)
from apps.users.models import User

GUEST_TODAY = "v" + "1" * 32
GUEST_YESTERDAY = "v" + "2" * 32
STAFF_KEY = "u999999"


@pytest.mark.django_db
class TestAnalyticsServices:
    """Сервисы считают метрики по просмотрам, присутствию и событиям."""

    @pytest.fixture(autouse=True)
    def analytics_data(self) -> None:
        """Создаёт пользователей, просмотры, события и сессии для проверок."""
        self.now = timezone.now()
        self.today = timezone.localdate()
        self.yesterday = self.today - timedelta(days=1)
        self.registered = User.objects.create_user(
            email="analytics-services@test.local", password="x"
        )
        # В тестовой БД есть пользователь из миграции — уводим его из «сегодня».
        User.objects.exclude(pk=self.registered.pk).update(
            date_joined=self.now - timedelta(days=30)
        )
        self.guest_key = GUEST_TODAY
        self.user_key = f"u{self.registered.pk}"

        today_start, _ = services.day_bounds(self.today)
        yesterday_start, _ = services.day_bounds(self.yesterday)
        old_dt = today_start - timedelta(days=40)

        PageView.objects.create(
            created_at=today_start + timedelta(hours=10),
            visitor_key=self.user_key,
            user=self.registered,
            path="/courts/",
            view_name="courts:list",
            referer_host="google.com",
            device=DeviceKind.DESKTOP,
        )
        PageView.objects.create(
            created_at=today_start + timedelta(hours=11),
            visitor_key=self.user_key,
            user=self.registered,
            path="/tournaments/",
            device=DeviceKind.DESKTOP,
        )
        PageView.objects.create(
            created_at=today_start + timedelta(hours=12),
            visitor_key=self.guest_key,
            user=None,
            path="/courts/",
            referer_host="google.com",
            device=DeviceKind.MOBILE,
        )
        PageView.objects.create(
            created_at=yesterday_start + timedelta(hours=9),
            visitor_key=GUEST_YESTERDAY,
            user=None,
            path="/courts/",
            device=DeviceKind.MOBILE,
        )
        PageView.objects.create(
            created_at=old_dt,
            visitor_key=self.guest_key,
            user=None,
            path="/old/",
            device=DeviceKind.MOBILE,
        )
        AnalyticsEvent.objects.create(
            created_at=today_start + timedelta(hours=10, minutes=5),
            visitor_key=self.guest_key,
            name="click:book",
            path="/courts/",
        )
        Presence.objects.create(
            visitor_key=self.guest_key,
            user=None,
            first_seen=self.now - timedelta(seconds=120),
            last_seen=self.now - timedelta(seconds=10),
            current_path="/courts/",
            current_title="Корты",
            device=DeviceKind.MOBILE,
            pageviews=2,
        )
        Presence.objects.create(
            visitor_key=STAFF_KEY,
            user=None,
            first_seen=self.now - timedelta(seconds=700),
            last_seen=self.now - timedelta(seconds=600),
            current_path="/tournaments/",
            device=DeviceKind.DESKTOP,
            pageviews=1,
        )

    def test_day_stats_counts_visitors_and_guests(self) -> None:
        """Метрики за сегодня разделяют авторизованных и гостей."""
        stats = services.day_stats(self.today)
        assert stats.pageviews == 3
        assert stats.visitors == 2
        assert stats.registered_visitors == 1
        assert stats.guest_visitors == 1
        assert stats.events == 1
        assert stats.new_users == 1
        assert stats.avg_duration_sec == 105  # (110 + 100) / 2

    def test_range_stats_sums_period_and_uses_cache(self) -> None:
        """Метрики за 7 дней включают вчерашний день и не считаются по старью."""
        with override_settings(TESTING=False):
            stats = services.range_stats(7)
        assert stats.pageviews == 4
        assert stats.visitors == 3
        assert stats.registered_visitors == 1
        assert stats.guest_visitors == 2

    def test_online_snapshot_window(self) -> None:
        """Онлайн учитывает только сессии внутри окна и разделяет статусы."""
        snapshot = services.get_online_snapshot()
        assert snapshot.total == 1
        assert snapshot.guests == 1
        assert snapshot.registered == 0
        assert snapshot.window_seconds == 300
        assert [session.visitor_key for session in snapshot.sessions] == [
            self.guest_key
        ]

    def test_online_snapshot_registered_user(self) -> None:
        """Авторизованная сессия попадает в счётчик авторизованных."""
        Presence.objects.create(
            visitor_key=self.user_key,
            user=self.registered,
            first_seen=self.now - timedelta(seconds=30),
            last_seen=self.now - timedelta(seconds=2),
            current_path="/profile/",
        )
        snapshot = services.get_online_snapshot()
        assert snapshot.total == 2
        assert snapshot.registered == 1
        assert snapshot.guests == 1

    def test_top_pages_referers_devices_events(self) -> None:
        """Топы за сегодня корректно группируют просмотры."""
        start_dt, end_dt = services.day_bounds(self.today)
        pages = services.top_pages(start_dt, end_dt)
        assert pages[0] == {"path": "/courts/", "views": 2, "visitors": 2}
        assert {"path": "/tournaments/", "views": 1, "visitors": 1} in pages

        referers = services.top_referers(start_dt, end_dt)
        assert referers == [{"host": "google.com", "views": 2, "visitors": 2}]

        devices = services.device_breakdown(start_dt, end_dt)
        assert devices[0] == {"label": "Компьютер", "views": 2, "share": 67}
        assert devices[1] == {"label": "Смартфон", "views": 1, "share": 33}

        events = services.top_events(start_dt, end_dt)
        assert events == [{"name": "click:book", "total": 1}]

    def test_visitor_history(self) -> None:
        """История посетителя возвращает его просмотры от новых к старым."""
        history = services.visitor_history(self.guest_key, limit=10)
        assert [view.path for view in history] == ["/courts/", "/old/"]
        assert services.visitor_history("v" + "f" * 32) == []

    def test_daily_series_uses_rollup_for_yesterday_and_live_today(self) -> None:
        """График берёт прошлый день из среза, а сегодняшний считает вживую."""
        DailyStat.objects.create(
            date=self.yesterday,
            pageviews=9,
            visitors=5,
            registered_visitors=2,
            guest_visitors=3,
        )
        points = services.daily_series(2)
        assert [point["label"] for point in points] == [
            f"{self.yesterday:%d.%m}",
            f"{self.today:%d.%m}",
        ]
        assert points[0]["visitors"] == 5
        assert points[0]["pageviews"] == 9
        assert points[1]["visitors"] == 2
        assert points[1]["pageviews"] == 3
        assert points[0]["height"] == 100
        assert points[1]["height"] == 40

    def test_refresh_daily_stat_upserts(self) -> None:
        """Пересчёт среза создаёт и обновляет запись за дату."""
        stat = services.refresh_daily_stat(self.today)
        assert stat.date == self.today
        assert stat.pageviews == 3
        assert stat.visitors == 2
        assert stat.registered_visitors == 1
        assert stat.guest_visitors == 1
        assert stat.events == 1
        assert stat.avg_duration_sec == 105

        stat.refresh_from_db()
        PageView.objects.create(
            created_at=self.now, visitor_key="v" + "9" * 32, path="/new/"
        )
        updated = services.refresh_daily_stat(self.today)
        assert updated.pk == stat.pk
        assert updated.pageviews == 4
        assert DailyStat.objects.filter(date=self.today).count() == 1
