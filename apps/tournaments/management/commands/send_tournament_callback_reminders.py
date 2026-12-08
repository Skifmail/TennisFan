"""Плановая отправка напоминаний администраторам о перезвонах игрокам по турнирам."""

from typing import Any

from django.core.management.base import BaseCommand, CommandParser
from loguru import logger

from apps.tournaments.crm_service import send_due_callback_reminders


class Command(BaseCommand):
    """Запускается cron каждый час и отправляет наступившие напоминания о перезвоне."""

    help = "Отправить администраторам напоминания о перезвонах игрокам по турнирам"

    def add_arguments(self, parser: CommandParser) -> None:
        """Добавить флаг --dry-run для проверки без отправки."""
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Только посчитать количество наступивших напоминаний без отправки",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """Выполнить проверку и отправку напоминаний о перезвонах."""
        dry_run = bool(options["dry_run"])
        count = send_due_callback_reminders(dry_run=dry_run)
        logger.info(
            "CRM турниров: {} напоминаний о перезвоне (dry_run={})",
            count,
            dry_run,
        )
