"""Пересчёт дневных срезов аналитики для графика и карточек периодов."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.core.management.base import BaseCommand, CommandParser
from django.utils import timezone
from loguru import logger

from apps.analytics.services import refresh_daily_stat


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
            default=2,
            help="Сколько последних дней пересчитать, включая сегодняшний.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """Пересчитать срезы и записать итог в лог.

        Args:
            *args: Позиционные аргументы Django.
            **options: Разобранные опции команды.
        """
        days = max(1, int(options.get("days") or 2))
        today = timezone.localdate()
        refreshed = 0
        for offset in range(days):
            day = today - timedelta(days=offset)
            try:
                refresh_daily_stat(day)
                refreshed += 1
            except (
                Exception
            ) as exc:  # noqa: BLE001 - один день не должен срывать остальные
                logger.exception(
                    "Analytics: не удалось пересчитать срез за {}: {}", day, exc
                )
        logger.info("Analytics: пересчитано дневных срезов: {}", refreshed)
