"""Юнит-тесты сводки: периоды, график, регистрации, архив и бюджет запросов."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from importlib import import_module
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from django.apps import apps as django_apps
from django.conf import settings
from django.core.management import call_command
from django.test import override_settings
from zoneinfo import ZoneInfo

from apps.analytics import services
from apps.analytics.events import EVENT_LABELS
from apps.analytics.models import AnalyticsEvent, DailyStat, PageView, Presence
from apps.core.models import LegalAcceptanceLog
from apps.users.models import User

MSK = ZoneInfo("Europe/Moscow")
NOW = datetime(2026, 12, 23, 12, 30, tzinfo=MSK)
TODAY = NOW.date()
MAX_SUMMARY_QUERIES = 10
MAX_BREAKDOWN_QUERIES = 4


@pytest.fixture(autouse=True)
def frozen_now() -> Any:
    """Замораживает время на полудне 23 декабря 2026 года."""
    with mock.patch("django.utils.timezone.now", return_value=NOW):
        yield


def key(number: int, prefix: str = "v") -> str:
    """Собрать ключ гостя с заданным номером."""
    return f"{prefix}{number:032d}"


def view(day: date, visitor: str, hour: int = 10) -> PageView:
    """Создать просмотр в указанные сутки."""
    moment = datetime(day.year, day.month, day.day, hour, tzinfo=MSK)
    return PageView.objects.create(created_at=moment, visitor_key=visitor, path="/")


def visit(day: date, visitor: str, seconds: int, **extra: Any) -> Presence:
    """Создать визит заданной длительности."""
    start = datetime(day.year, day.month, day.day, 10, tzinfo=MSK)
    return Presence.objects.create(
        visitor_key=visitor,
        day=day,
        first_seen=start,
        last_seen=start + timedelta(seconds=seconds),
        pageviews=1,
        **extra,
    )


def self_registered(email: str, joined: datetime, **extra: Any) -> User:
    """Создать пользователя с журналом согласий, как после формы регистрации."""
    user = User.objects.create(email=email, date_joined=joined, **extra)
    log = LegalAcceptanceLog.objects.create(
        user=user, document_slug="terms", document_version="1", source="registration"
    )
    LegalAcceptanceLog.objects.filter(pk=log.pk).update(accepted_at=joined)
    return user


@pytest.mark.django_db
class TestPeriods:
    """Показатели периодов складываются из архива и живых дней."""

    def test_unique_visitors_are_not_summed_by_days(self) -> None:
        """Один человек за три дня остаётся одним уникальным за неделю."""
        for offset in range(3):
            view(TODAY - timedelta(days=offset), key(1))
        view(TODAY, "u7")
        week = services.build_summary().period(7)
        assert (week.visitors, week.registered_visitors, week.guest_visitors) == (
            2,
            1,
            1,
        )
        assert week.pageviews == 4

    def test_year_uses_archive_and_hides_unknown_uniques(self) -> None:
        """Год помнит удалённые просмотры, а неизвестных уникальных не выдумывает."""
        DailyStat.objects.create(
            date=TODAY - timedelta(days=200),
            pageviews=50,
            visitors=9,
            events=4,
            visits=10,
            duration_total_sec=3000,
        )
        view(TODAY, key(1))
        summary = services.build_summary()
        assert summary.period(90).pageviews == 1
        assert summary.period(365).pageviews == 51
        assert summary.period(365).events == 4
        assert summary.period(365).visitors is None
        assert summary.period(90).visitors == 1

    def test_average_time_is_weighted_by_visits(self) -> None:
        """Среднее за период — общее время, делённое на число визитов."""
        DailyStat.objects.create(
            date=TODAY - timedelta(days=5),
            pageviews=3,
            visits=3,
            duration_total_sec=300,
        )
        visit(TODAY, key(1), 900)
        summary = services.build_summary()
        assert summary.period(1).avg_duration_sec == 900
        assert summary.period(7).avg_duration_sec == 300

    def test_deleted_account_stays_registered(self) -> None:
        """Просмотры удалённого аккаунта не превращаются в гостевые."""
        view(TODAY, "u15")
        today = services.build_summary().period(1)
        assert (today.registered_visitors, today.guest_visitors) == (1, 0)

    def test_only_self_registrations_are_counted(self) -> None:
        """Сотрудники, служебные и созданные в админке аккаунты не считаются."""
        User.objects.update(date_joined=NOW - timedelta(days=800))
        self_registered("self@test.local", NOW - timedelta(hours=1))
        self_registered("staff@test.local", NOW - timedelta(hours=1), is_staff=True)
        self_registered("start@test.local", NOW - timedelta(days=200))
        User.objects.create(email="by-admin@test.local", date_joined=NOW)
        User.objects.create(email="donation-guest@tennisfan.ru", date_joined=NOW)
        User.objects.create(
            email="before-log@test.local", date_joined=NOW - timedelta(days=300)
        )
        summary = services.build_summary()
        assert summary.period(1).new_users == 1
        assert summary.period(365).new_users == 3

    def test_summary_query_budget(self, django_assert_max_num_queries: Any) -> None:
        """Вся сводка с графиком укладывается в фиксированное число запросов."""
        for offset in range(40):
            view(TODAY - timedelta(days=offset), key(offset))
        with django_assert_max_num_queries(MAX_SUMMARY_QUERIES):
            services.build_summary()
        with django_assert_max_num_queries(MAX_BREAKDOWN_QUERIES):
            services.build_breakdown(90)

    @override_settings(TESTING=False)
    def test_snapshot_is_cached(self, django_assert_num_queries: Any) -> None:
        """Повторное открытие страницы не пересчитывает сводку."""
        view(TODAY, key(1))
        first = services.get_summary()
        view(TODAY, key(2))
        with django_assert_num_queries(0):
            assert services.get_summary() == first
        assert first.points[-1]["visitors"] == first.period(1).visitors == 1


@pytest.mark.django_db
class TestChart:
    """График начинается с первого дня данных и не зависит от cron."""

    def test_starts_from_first_day_with_data(self) -> None:
        """Дни до запуска аналитики не рисуются нулями."""
        view(TODAY - timedelta(days=5), key(1))
        view(TODAY, key(1))
        summary = services.build_summary()
        points = summary.chart(30)
        assert summary.data_start == TODAY - timedelta(days=5)
        assert [point["visitors"] for point in points] == [1, 0, 0, 0, 0, 1]
        assert points[1]["height"] == 0 < points[0]["height"]

    def test_days_missed_by_cron_are_counted_live(self) -> None:
        """Пропущенный ночной пересчёт не оставляет дыру на графике."""
        DailyStat.objects.create(
            date=TODAY - timedelta(days=6), pageviews=2, visitors=2
        )
        view(TODAY - timedelta(days=3), key(1))
        points = {p["date"]: p["visitors"] for p in services.build_summary().chart(30)}
        assert points[TODAY - timedelta(days=6)] == 2
        assert points[TODAY - timedelta(days=3)] == 1


@pytest.mark.django_db
class TestNightlyArchive:
    """Ночная задача сначала сохраняет итоги, затем удаляет визиты."""

    def test_prune_archives_days_before_deleting_visits(self) -> None:
        """Итоги дня остаются после удаления визитов и не затираются повторно."""
        old, yesterday = TODAY - timedelta(days=3), TODAY - timedelta(days=1)
        for day in (old, yesterday, TODAY):
            view(day, key(1))
            visit(day, key(1), 600)

        call_command("analytics_prune")
        call_command("analytics_prune")
        call_command("analytics_rollup", days=7)

        assert set(Presence.objects.values_list("day", flat=True)) == {yesterday, TODAY}
        stat = DailyStat.objects.get(date=old)
        assert (stat.visits, stat.duration_total_sec, stat.avg_duration_sec) == (
            1,
            600,
            600,
        )

    def test_manual_rollup_does_not_erase_days_without_raw_data(self) -> None:
        """Пересчёт за год не заменяет архив нулями: сырых данных уже нет."""
        old = TODAY - timedelta(days=120)
        DailyStat.objects.create(date=old, pageviews=500, visitors=40, events=7)

        call_command("analytics_rollup", days=365)

        stat = DailyStat.objects.get(date=old)
        assert (stat.pageviews, stat.visitors, stat.events) == (500, 40, 7)

    def test_visitor_active_around_midnight_is_online_once(self) -> None:
        """Визиты до и после полуночи не удваивают человека в онлайне."""
        midnight = datetime(2026, 12, 23, tzinfo=MSK)
        for number, moment in enumerate(
            (midnight - timedelta(minutes=1), midnight + timedelta(minutes=1))
        ):
            Presence.objects.create(
                visitor_key=key(1),
                day=moment.date(),
                first_seen=moment,
                last_seen=moment,
                current_path=f"/{number}/",
            )

        with mock.patch(
            "django.utils.timezone.now", return_value=midnight + timedelta(minutes=2)
        ):
            online = services.get_online_snapshot()
            crowded = services.get_online_snapshot(limit=1)

        assert (online.total, len(online.sessions)) == (1, 1)
        assert online.sessions[0].current_path == "/1/"
        assert crowded.total == 1

    def test_rollup_is_not_in_frequent_cron_loop(self) -> None:
        """Пересчёт не запускается каждые 10 минут."""
        from apps.core.management.commands.run_minute_cron_tasks import (
            PERIODIC_CRON_SCHEDULE,
        )

        assert "analytics_rollup" not in {name for _, name in PERIODIC_CRON_SCHEDULE}

    def test_migration_rebuilds_visits_from_pageviews(self) -> None:
        """Миграция исправляет уже накопленные дни по сырым просмотрам."""
        old = TODAY - timedelta(days=4)
        start = datetime(old.year, old.month, old.day, 10, tzinfo=MSK)
        for minutes in (0, 10, 60, 65):
            PageView.objects.create(
                created_at=start + timedelta(minutes=minutes),
                visitor_key=key(1),
                path="/",
            )
        view(TODAY, key(1))
        visit(TODAY, key(1), 200_000)
        DailyStat.objects.create(date=old, avg_duration_sec=99_999, pageviews=4)

        migration = import_module("apps.analytics.migrations.0003_rebuild_visits")
        migration.rebuild_visits(django_apps, None)

        stat = DailyStat.objects.get(date=old)
        assert (stat.visits, stat.duration_total_sec, stat.avg_duration_sec) == (
            2,
            900,
            450,
        )
        assert Presence.objects.get().duration_seconds == 0


class TestEventMarkup:
    """Разметка кнопок и список названий событий не расходятся."""

    def test_every_marked_button_has_russian_label(self) -> None:
        """Каждое имя из шаблонов подписано, и каждая подпись используется."""
        names: set[str] = set()
        for template in (Path(settings.BASE_DIR) / "templates").rglob("*.html"):
            if template.parts[-2] != "analytics":
                names |= set(
                    re.findall(
                        r'data-(?:analytics|metrika-goal)="([^"]+)"',
                        template.read_text(encoding="utf-8"),
                    )
                )
        assert names == set(EVENT_LABELS)

    @pytest.mark.django_db
    def test_events_are_shown_with_labels(self) -> None:
        """В блоке кликов видно русское название события."""
        AnalyticsEvent.objects.create(
            created_at=NOW, visitor_key=key(1), name="tournament_cta_click"
        )
        events = services.build_breakdown(7)["events"]
        assert events == [
            {
                "name": "tournament_cta_click",
                "label": EVENT_LABELS["tournament_cta_click"],
                "total": 1,
            }
        ]
