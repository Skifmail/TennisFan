"""Объединённая ежеминутная cron-команда для снижения нагрузки на CPU.

Вместо одновременного запуска трёх отдельных процессов Python + Django
каждую минуту (что создавало пики CPU до 100% на сервере), все минутные
задачи выполняются последовательно в одном процессе с изоляцией ошибок.
"""

from __future__ import annotations

from typing import Final

from django.core.management import call_command
from django.core.management.base import BaseCommand
from loguru import logger

MINUTE_CRON_COMMANDS: Final[tuple[str, ...]] = (
    "process_camp_reservations",
    "process_notifications",
    "process_chat_invitations",
)


class Command(BaseCommand):
    """Запускает ежеминутные фоновые задачи в одном процессе Django."""

    help = "Запустить все ежеминутные cron-задачи последовательно в одном процессе."

    def handle(self, *args: object, **options: object) -> None:
        """Последовательно вызывает каждую минутную команду с изоляцией ошибок."""
        for command_name in MINUTE_CRON_COMMANDS:
            try:
                call_command(command_name)
            except Exception:
                logger.exception(
                    "Ошибка при выполнении минутной cron-команды {}",
                    command_name,
                )
