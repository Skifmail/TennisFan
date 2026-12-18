"""Очистка устаревших сырых данных аналитики по политике хранения."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db.models import QuerySet
from django.utils import timezone
from loguru import logger

from apps.analytics.models import AnalyticsEvent, PageView, Presence

BATCH_SIZE = 5000


def _delete_in_batches(queryset: QuerySet[Any]) -> int:
    """Удалить записи пачками, чтобы не держать долгую блокировку таблицы.

    Args:
        queryset: Отфильтрованный набор записей на удаление.

    Returns:
        int: Количество удалённых записей.
    """
    model = queryset.model
    total = 0
    while True:
        ids = list(queryset.order_by("pk").values_list("pk", flat=True)[:BATCH_SIZE])
        if not ids:
            break
        deleted, _ = model.objects.filter(pk__in=ids).delete()
        total += deleted
    return total


class Command(BaseCommand):
    """Удаляет старые просмотры, события и неактивные сессии присутствия."""

    help = (
        "Удалить просмотры и события старше ANALYTICS_RETENTION_DAYS "
        "и сессии присутствия старше ANALYTICS_PRESENCE_RETENTION_HOURS."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        """Выполнить очистку и записать итог в лог.

        Args:
            *args: Позиционные аргументы Django.
            **options: Разобранные опции команды.
        """
        now = timezone.now()
        retention_days = max(1, int(getattr(settings, "ANALYTICS_RETENTION_DAYS", 90)))
        retention_hours = max(
            1, int(getattr(settings, "ANALYTICS_PRESENCE_RETENTION_HOURS", 48))
        )
        cutoff = now - timedelta(days=retention_days)
        presence_cutoff = now - timedelta(hours=retention_hours)

        pageviews_deleted = _delete_in_batches(
            PageView.objects.filter(created_at__lt=cutoff)
        )
        events_deleted = _delete_in_batches(
            AnalyticsEvent.objects.filter(created_at__lt=cutoff)
        )
        presence_deleted = _delete_in_batches(
            Presence.objects.filter(last_seen__lt=presence_cutoff)
        )
        logger.info(
            "Analytics: очистка завершена: просмотров={}, событий={}, сессий={}",
            pageviews_deleted,
            events_deleted,
            presence_deleted,
        )
