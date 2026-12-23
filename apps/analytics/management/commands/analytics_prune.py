"""Ночное обслуживание аналитики: архив закрытых дней и удаление сырых данных."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.core.management.base import BaseCommand
from django.db.models import QuerySet
from django.utils import timezone
from loguru import logger

from apps.analytics import archive, services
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
    """Сохраняет итоги закрытых дней, затем удаляет старые просмотры и визиты."""

    help = (
        "Сохранить дневные итоги, удалить просмотры и события старше "
        "ANALYTICS_RETENTION_DAYS и визиты старше ANALYTICS_PRESENCE_RETENTION_HOURS."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        """Сохранить итоги и выполнить очистку.

        Если итоги сохранить не удалось, ошибка прерывает команду и визиты не
        удаляются: следующий запуск досчитает пропущенные дни.

        Args:
            *args: Позиционные аргументы Django.
            **options: Разобранные опции команды.
        """
        archived = archive.archive_closed_days()
        cutoff = timezone.now() - timedelta(days=services.retention_days())

        pageviews_deleted = _delete_in_batches(
            PageView.objects.filter(created_at__lt=cutoff)
        )
        events_deleted = _delete_in_batches(
            AnalyticsEvent.objects.filter(created_at__lt=cutoff)
        )
        presence_deleted = _delete_in_batches(
            Presence.objects.filter(day__lt=archive.oldest_visit_day())
        )
        logger.info(
            "Analytics: дней в архив={}, удалено: просмотров={}, событий={}, визитов={}",
            archived,
            pageviews_deleted,
            events_deleted,
            presence_deleted,
        )
