"""Ручной пересчёт дневных итогов аналитики.

По расписанию итоги сохраняет ``analytics_prune`` раз в сутки.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Final

from django.core.management.base import BaseCommand, CommandParser
from django.utils import timezone
from loguru import logger

from apps.analytics import archive

DEFAULT_DAYS: Final = 2


class Command(BaseCommand):
    """Обновляет DailyStat за сегодня и предыдущие дни."""

    help = "Пересчитать дневные срезы аналитики за последние N дней (по умолчанию 2)."

    def add_arguments(self, parser: CommandParser) -> None:
        """Добавить аргумент количества дней.

        Args:
            parser: Парсер аргументов команды.
        """
        parser.add_argument(
            "--days",
            type=int,
            default=DEFAULT_DAYS,
            help="Сколько последних дней пересчитать, включая сегодняшний.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """Пересчитать срезы и записать итог в лог.

        Args:
            *args: Позиционные аргументы Django.
            **options: Разобранные опции команды.
        """
        days = max(1, int(options.get("days") or DEFAULT_DAYS))
        today = timezone.localdate()
        saved = archive.archive_days(today - timedelta(days=days - 1), today)
        logger.info("Analytics: пересчитано дневных итогов: {}", saved)
