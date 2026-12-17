"""Объединённая ежеминутная cron-команда для снижения нагрузки на CPU.

Поддерживает два режима:
- разовый запуск (``python manage.py run_minute_cron_tasks``);
- постоянный цикл (``python manage.py run_minute_cron_tasks --loop``) для
  контейнера ``cron``: Django загружается в память один раз и просыпается раз
  в минуту без холодного старта интерпретатора и без пиков CPU до 100%.
"""

from __future__ import annotations

import signal
import threading
import time
from typing import Final

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandParser
from django.db import close_old_connections
from loguru import logger

MINUTE_CRON_COMMANDS: Final[tuple[str, ...]] = (
    "process_camp_reservations",
    "process_notifications",
    "process_chat_invitations",
)
DEFAULT_LOOP_INTERVAL_SECONDS: Final = 60


def run_minute_batch() -> None:
    """Выполнить все ежеминутные задачи последовательно с изоляцией ошибок."""
    close_old_connections()
    for command_name in MINUTE_CRON_COMMANDS:
        try:
            call_command(command_name)
        except Exception:
            logger.exception(
                "Ошибка при выполнении минутной cron-команды {}",
                command_name,
            )
    close_old_connections()


class Command(BaseCommand):
    """Запускает ежеминутные фоновые задачи в одном процессе Django."""

    help = "Запустить все ежеминутные cron-задачи последовательно в одном процессе."

    def add_arguments(self, parser: CommandParser) -> None:
        """Добавить аргументы постоянного цикла и интервала опроса."""
        parser.add_argument(
            "--loop",
            action="store_true",
            help="Не завершать процесс: выполнять задачи циклично в одном процессе Django.",
        )
        parser.add_argument(
            "--interval",
            type=int,
            default=DEFAULT_LOOP_INTERVAL_SECONDS,
            help="Интервал между запусками в секундах (по умолчанию 60).",
        )

    def handle(self, *args: object, **options: object) -> None:
        """Выполнить задачи разово либо в постоянном цикле до SIGTERM/SIGINT."""
        loop = bool(options.get("loop"))
        raw_interval = options.get("interval")
        interval = max(
            5,
            (
                raw_interval
                if isinstance(raw_interval, int)
                else DEFAULT_LOOP_INTERVAL_SECONDS
            ),
        )
        if not loop:
            run_minute_batch()
            return

        stop_event = threading.Event()

        def _handle_stop(signum: int, _frame: object) -> None:
            logger.info("Остановка цикла минутных задач по сигналу {}", signum)
            stop_event.set()

        signal.signal(signal.SIGTERM, _handle_stop)
        signal.signal(signal.SIGINT, _handle_stop)

        logger.info(
            "Запущен постоянный цикл минутных задач (интервал {} сек): {}",
            interval,
            ", ".join(MINUTE_CRON_COMMANDS),
        )
        while not stop_event.is_set():
            started = time.monotonic()
            run_minute_batch()
            elapsed = time.monotonic() - started
            wait_seconds = max(1.0, interval - elapsed)
            stop_event.wait(wait_seconds)
