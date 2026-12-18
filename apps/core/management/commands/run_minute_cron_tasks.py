"""Объединённый планировщик частых cron-задач в одном прогретом процессе Django.

Поддерживает два режима:
- разовый запуск (``python manage.py run_minute_cron_tasks``) — выполняет только
  ежеминутные задачи;
- постоянный цикл (``python manage.py run_minute_cron_tasks --loop``) для
  контейнера ``cron``: Django загружается в память один раз и запускает все
  частые задачи (раз в 1, 5, 10, 15 и 30 минут) без ежеминутного холодного
  старта интерпретатора и без пиков CPU до 100%.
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

PERIODIC_CRON_SCHEDULE: Final[tuple[tuple[int, str], ...]] = (
    # Ежеминутные задачи
    (1, "process_camp_reservations"),
    (1, "process_notifications"),
    (1, "process_chat_invitations"),
    # Каждые 5 минут
    (5, "process_junior_league"),
    (5, "notification_queue_status"),
    # Каждые 10 минут
    (10, "analytics_rollup"),
    (10, "generate_brackets_past_deadlines"),
    (10, "process_tournament_postpayment_window"),
    # Каждые 15 минут
    (15, "auto_accept_stale_proposals"),
    (15, "process_sparring_responses"),
    (15, "sync_court_schedules"),
    # Каждые 30 минут
    (30, "sync_private_chat_access"),
)

# Сетевые задачи, которые могут выполняться десятки секунд и не должны
# задерживать ежеминутные уведомления в основном цикле.
ASYNC_CRON_COMMANDS: Final[frozenset[str]] = frozenset({"sync_court_schedules"})

DEFAULT_LOOP_INTERVAL_SECONDS: Final = 60


def _run_single_command(command_name: str) -> None:
    """Выполнить одну management-команду с изоляцией ошибок и очисткой соединений."""
    close_old_connections()
    try:
        call_command(command_name)
    except Exception:
        logger.exception(
            "Ошибка при выполнении периодической cron-команды {}",
            command_name,
        )
    finally:
        close_old_connections()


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


def commands_due_for_tick(tick_number: int) -> tuple[str, ...]:
    """Вернуть список команд, которые должны запуститься на данном тике цикла.

    Args:
        tick_number: Порядковый номер минутного тика (начиная с 0).

    Returns:
        Кортеж имён management-команд для выполнения.
    """
    return tuple(
        command_name
        for interval_minutes, command_name in PERIODIC_CRON_SCHEDULE
        if tick_number % interval_minutes == 0
    )


def run_periodic_tick(
    tick_number: int,
    *,
    async_threads: dict[str, threading.Thread] | None = None,
) -> None:
    """Выполнить все периодические задачи, запланированные на указанный тик.

    Args:
        tick_number: Номер минутного тика (0, 1, 2, ...).
        async_threads: Словарь активных фоновых потоков для долгих сетевых задач.
    """
    due_commands = commands_due_for_tick(tick_number)
    close_old_connections()
    for command_name in due_commands:
        if async_threads is not None and command_name in ASYNC_CRON_COMMANDS:
            running = async_threads.get(command_name)
            if running is not None and running.is_alive():
                logger.warning(
                    "Пропуск запуска {}: предыдущий запуск ещё выполняется",
                    command_name,
                )
                continue
            worker = threading.Thread(
                target=_run_single_command,
                args=(command_name,),
                name=f"cron-{command_name}",
                daemon=True,
            )
            async_threads[command_name] = worker
            worker.start()
            continue

        try:
            call_command(command_name)
        except Exception:
            logger.exception(
                "Ошибка при выполнении периодической cron-команды {}",
                command_name,
            )
    close_old_connections()


class Command(BaseCommand):
    """Запускает частые фоновые задачи в одном прогретом процессе Django."""

    help = "Запустить частые cron-задачи в одном процессе (разово или с --loop)."

    def add_arguments(self, parser: CommandParser) -> None:
        """Добавить аргументы постоянного цикла и интервала опроса."""
        parser.add_argument(
            "--loop",
            action="store_true",
            help="Не завершать процесс: выполнять задачи 1/5/10/15/30 мин в одном процессе Django.",
        )
        parser.add_argument(
            "--interval",
            type=int,
            default=DEFAULT_LOOP_INTERVAL_SECONDS,
            help="Интервал между тиками в секундах (по умолчанию 60).",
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
            logger.info("Остановка цикла периодических задач по сигналу {}", signum)
            stop_event.set()

        signal.signal(signal.SIGTERM, _handle_stop)
        signal.signal(signal.SIGINT, _handle_stop)

        async_threads: dict[str, threading.Thread] = {}
        logger.info(
            "Запущен постоянный цикл периодических задач (тик {} сек, задач: {})",
            interval,
            len(PERIODIC_CRON_SCHEDULE),
        )
        tick = 0
        while not stop_event.is_set():
            started = time.monotonic()
            run_periodic_tick(tick, async_threads=async_threads)
            tick += 1
            elapsed = time.monotonic() - started
            wait_seconds = max(1.0, interval - elapsed)
            stop_event.wait(wait_seconds)
