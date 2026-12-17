"""Тесты оптимизаций производительности: кэш счётчиков, подписки, cron и S3."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase

from apps.core.management.commands.run_minute_cron_tasks import (
    MINUTE_CRON_COMMANDS,
    commands_due_for_tick,
    run_periodic_tick,
)
from apps.subscriptions.middleware import FreeSubscriptionMiddleware
from apps.subscriptions.models import SubscriptionTier
from apps.users.context_processors import (
    invalidate_nav_event_counters_cache,
    nav_event_counters,
)
from apps.users.nav_counters import NavEventCounters
from tests.support.factories import make_user


class MinuteCronTasksTestCase(SimpleTestCase):
    """Единая ежеминутная команда изолирует сбои и запускает все 3 задачи."""

    def test_runs_all_minute_commands_even_if_one_fails(self) -> None:
        called: list[str] = []

        def fake_call_command(name: str, *args: object, **kwargs: object) -> None:
            called.append(name)
            if name == "process_notifications":
                raise RuntimeError("boom")

        with (
            patch(
                "apps.core.management.commands.run_minute_cron_tasks.close_old_connections"
            ),
            patch(
                "apps.core.management.commands.run_minute_cron_tasks.call_command",
                side_effect=fake_call_command,
            ),
        ):
            call_command("run_minute_cron_tasks")

        self.assertEqual(tuple(called), MINUTE_CRON_COMMANDS)

    def test_periodic_schedule_dispatches_by_interval_without_cold_cron(self) -> None:
        self.assertEqual(commands_due_for_tick(1), MINUTE_CRON_COMMANDS)
        self.assertIn("process_junior_league", commands_due_for_tick(5))
        self.assertNotIn("generate_brackets_past_deadlines", commands_due_for_tick(5))
        self.assertIn("generate_brackets_past_deadlines", commands_due_for_tick(10))
        self.assertIn("sync_court_schedules", commands_due_for_tick(15))
        self.assertNotIn("sync_private_chat_access", commands_due_for_tick(15))
        self.assertIn("sync_private_chat_access", commands_due_for_tick(30))

        called: list[str] = []
        with (
            patch(
                "apps.core.management.commands.run_minute_cron_tasks.close_old_connections"
            ),
            patch(
                "apps.core.management.commands.run_minute_cron_tasks.call_command",
                side_effect=lambda name, *a, **kw: called.append(name),
            ),
        ):
            run_periodic_tick(5)

        self.assertIn("process_notifications", called)
        self.assertIn("process_junior_league", called)
        self.assertNotIn("sync_court_schedules", called)


class NavEventCountersCacheTestCase(TestCase):
    """Кэш счётчиков навигации экономит SQL, но не задерживает уведомления."""

    def setUp(self) -> None:
        cache.clear()
        self.user = make_user(email="nav-cache@test.local")
        self.factory = RequestFactory()

    def test_caches_heavy_counters_and_uses_fresh_unread_count(self) -> None:
        request = self.factory.get("/")
        request.user = self.user

        with (
            patch(
                "apps.users.context_processors.get_nav_event_counters",
                return_value=NavEventCounters(tournaments=2, matches=1),
            ) as mock_heavy,
            patch(
                "apps.users.context_processors.get_unread_notifications_count",
                side_effect=[3, 0],
            ),
        ):
            first = nav_event_counters(request)["nav_event_counters"]
            second = nav_event_counters(request)["nav_event_counters"]

        self.assertEqual(mock_heavy.call_count, 1)
        self.assertEqual(first.tournaments, 2)
        self.assertEqual(first.notifications, 3)
        self.assertEqual(first.total, 6)
        self.assertEqual(second.tournaments, 2)
        self.assertEqual(second.notifications, 0)
        self.assertEqual(second.total, 3)

        invalidate_nav_event_counters_cache(self.user.pk)
        with (
            patch(
                "apps.users.context_processors.get_nav_event_counters",
                return_value=NavEventCounters(tournaments=0),
            ) as mock_after,
            patch(
                "apps.users.context_processors.get_unread_notifications_count",
                return_value=0,
            ),
        ):
            third = nav_event_counters(request)["nav_event_counters"]
        self.assertEqual(mock_after.call_count, 1)
        self.assertEqual(third.total, 0)


class FreeSubscriptionMiddlewareCacheTestCase(TestCase):
    """Повторные запросы пользователя не дёргают БД в FreeSubscriptionMiddleware."""

    def setUp(self) -> None:
        cache.clear()
        SubscriptionTier.objects.get_or_create(
            name="free",
            defaults={"display_name": "Free", "price": 0},
        )
        self.user = make_user(email="sub-cache@test.local")
        self.factory = RequestFactory()

    def test_caches_subscription_check_across_requests(self) -> None:
        middleware = FreeSubscriptionMiddleware(lambda req: HttpResponse("ok"))
        request = self.factory.get("/")
        request.user = self.user

        fake_sub = MagicMock(end_date=None)
        with patch(
            "apps.subscriptions.middleware.ensure_current_subscription",
            return_value=fake_sub,
        ) as mock_ensure:
            middleware(request)
            middleware(request)

        self.assertEqual(mock_ensure.call_count, 1)


class DokployComposeS3CustomDomainTestCase(SimpleTestCase):
    """Dokploy compose пробрасывает S3_CUSTOM_DOMAIN и не дергает healthcheck каждые 20с."""

    def test_s3_custom_domain_present_in_dokploy_compose(self) -> None:
        compose = (Path(settings.BASE_DIR) / "docker-compose.dokploy.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("S3_CUSTOM_DOMAIN:", compose)
        self.assertNotIn("interval: 20s", compose)

    def test_home_public_cache_caches_when_not_testing(self) -> None:
        from django.test import override_settings

        from apps.core.views import _home_public_cache

        cache.clear()
        calls = 0

        def builder() -> list[int]:
            nonlocal calls
            calls += 1
            return [1, 2, 3]

        with override_settings(TESTING=False):
            first = _home_public_cache("test_home_block:v1", builder, timeout=60)
            second = _home_public_cache("test_home_block:v1", builder, timeout=60)

        self.assertEqual(first, [1, 2, 3])
        self.assertEqual(second, [1, 2, 3])
        self.assertEqual(calls, 1)
