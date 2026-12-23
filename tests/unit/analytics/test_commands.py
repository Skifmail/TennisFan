"""Юнит-тесты cron-команд аналитики: пересчёт срезов и очистка."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from apps.analytics.models import AnalyticsEvent, DailyStat, PageView, Presence


@pytest.mark.django_db
class TestAnalyticsRollupCommand:
    """Команда analytics_rollup пересчитывает дневные срезы."""

    def test_rollup_creates_and_updates_today_stat(self) -> None:
        """Срез за сегодня создаётся и пересчитывается при повторе."""
        now = timezone.now()
        PageView.objects.create(
            created_at=now, visitor_key="v" + "a" * 32, path="/courts/"
        )
        PageView.objects.create(
            created_at=now, visitor_key="v" + "b" * 32, path="/courts/"
        )
        AnalyticsEvent.objects.create(
            created_at=now,
            visitor_key="v" + "a" * 32,
            name="click:book",
            path="/courts/",
        )

        call_command("analytics_rollup", days=1)
        stat = DailyStat.objects.get(date=timezone.localdate())
        assert stat.pageviews == 2
        assert stat.visitors == 2
        assert stat.events == 1

        PageView.objects.create(
            created_at=now, visitor_key="v" + "a" * 32, path="/courts/"
        )
        call_command("analytics_rollup", days=1)
        stat.refresh_from_db()
        assert stat.pageviews == 3
        assert DailyStat.objects.count() == 1


@pytest.mark.django_db
class TestAnalyticsPruneCommand:
    """Команда analytics_prune удаляет устаревшие сырые данные."""

    def test_prune_deletes_old_and_keeps_recent(self) -> None:
        """Старые просмотры/события и сессии удаляются по настройкам хранения."""
        now = timezone.now()
        old_pageview = PageView.objects.create(
            created_at=now - timedelta(days=100),
            visitor_key="v" + "a" * 32,
            path="/old/",
        )
        recent_pageview = PageView.objects.create(
            created_at=now - timedelta(days=1),
            visitor_key="v" + "a" * 32,
            path="/new/",
        )
        old_event = AnalyticsEvent.objects.create(
            created_at=now - timedelta(days=100),
            visitor_key="v" + "a" * 32,
            name="click:old",
            path="/old/",
        )
        recent_event = AnalyticsEvent.objects.create(
            created_at=now - timedelta(days=1),
            visitor_key="v" + "a" * 32,
            name="click:new",
            path="/new/",
        )
        old_presence = Presence.objects.create(
            visitor_key="v" + "a" * 32,
            day=timezone.localdate() - timedelta(days=3),
            first_seen=now - timedelta(hours=80),
            last_seen=now - timedelta(hours=70),
            current_path="/old/",
        )
        recent_presence = Presence.objects.create(
            visitor_key="v" + "b" * 32,
            first_seen=now - timedelta(minutes=10),
            last_seen=now - timedelta(minutes=1),
            current_path="/new/",
        )

        with override_settings(
            ANALYTICS_RETENTION_DAYS=90, ANALYTICS_PRESENCE_RETENTION_HOURS=48
        ):
            call_command("analytics_prune")

        assert not PageView.objects.filter(pk=old_pageview.pk).exists()
        assert PageView.objects.filter(pk=recent_pageview.pk).exists()
        assert not AnalyticsEvent.objects.filter(pk=old_event.pk).exists()
        assert AnalyticsEvent.objects.filter(pk=recent_event.pk).exists()
        assert not Presence.objects.filter(pk=old_presence.pk).exists()
        assert Presence.objects.filter(pk=recent_presence.pk).exists()
