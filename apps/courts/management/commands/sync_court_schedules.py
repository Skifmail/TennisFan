"""Синхронизация кэша онлайн-расписания кортов с внешними виджетами бронирования.

Запуск:
    python manage.py sync_court_schedules
    python manage.py sync_court_schedules --days 7 --workers 4
    python manage.py sync_court_schedules --provider vivacrm --court-id 42
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from apps.courts.models import CourtScheduleProvider, CourtScheduleSource
from apps.courts.schedule.sync import DEFAULT_SYNC_DAYS, sync_all_sources


class Command(BaseCommand):
    """Обновить кэш свободных слотов кортов для всех активных источников."""

    help = (
        "Опросить настроенные виджеты бронирования кортов (FindSport, VivaCRM, "
        "YCLIENTS, 1С:Фитнес / Reservi, LundaPadel, Go2Sport, S3 Booking) "
        "и обновить локальный кэш свободных слотов."
    )

    def add_arguments(self, parser) -> None:
        """Аргументы командной строки."""
        parser.add_argument(
            "--days",
            type=int,
            default=DEFAULT_SYNC_DAYS,
            help="На сколько дней вперёд загружать расписание (по умолчанию 7).",
        )
        parser.add_argument(
            "--provider",
            type=str,
            choices=[code for code, _ in CourtScheduleProvider.choices],
            default=None,
            help="Синхронизировать только указанного провайдера.",
        )
        parser.add_argument(
            "--court-id",
            type=int,
            action="append",
            dest="court_ids",
            default=None,
            help="ID корта (можно указать несколько раз).",
        )
        parser.add_argument(
            "--source-id",
            type=int,
            action="append",
            dest="source_ids",
            default=None,
            help="ID источника CourtScheduleSource (можно указать несколько раз).",
        )
        parser.add_argument(
            "--workers",
            type=int,
            default=4,
            help="Количество потоков для HTTP-опроса провайдеров (по умолчанию 4).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Только показать список источников к опросу без сетевых запросов.",
        )

    def handle(self, *args, **options) -> None:
        """Выполнить синхронизацию расписания."""
        days = int(options["days"])
        provider = options.get("provider")
        court_ids = options.get("court_ids")
        source_ids = options.get("source_ids")
        workers = int(options["workers"])
        dry_run = bool(options.get("dry_run"))

        if dry_run:
            qs = CourtScheduleSource.objects.select_related("court").filter(
                is_enabled=True,
                court__is_active=True,
            )
            if provider:
                qs = qs.filter(provider=provider)
            if court_ids:
                qs = qs.filter(court_id__in=court_ids)
            if source_ids:
                qs = qs.filter(pk__in=source_ids)
            sources = list(qs.order_by("id"))
            self.stdout.write(
                f"Dry-run: активных источников к синхронизации — {len(sources)} (горизонт {days} дн.)."
            )
            for src in sources:
                self.stdout.write(
                    f"  #{src.pk} | {src.court.name} | {src.provider} | ext={src.external_id}"
                )
            return

        results = sync_all_sources(
            days=days,
            provider=provider,
            court_ids=court_ids,
            source_ids=source_ids,
            max_workers=workers,
        )
        if not results:
            self.stdout.write("Активных источников расписания не найдено.")
            return

        ok_count = sum(1 for r in results if r.ok)
        err_count = len(results) - ok_count
        total_slots = sum(r.slots_count for r in results if r.ok)

        for res in results:
            if res.ok:
                self.stdout.write(
                    f"  [OK] #{res.source_id} {res.court_name} "
                    f"({res.provider}:{res.external_id}) — слотов: {res.slots_count}"
                )
            else:
                self.stderr.write(
                    f"  [ERR] #{res.source_id} {res.court_name} "
                    f"({res.provider}:{res.external_id}) — {res.error}"
                )

        summary = (
            f"Готово: обновлено источников {ok_count}/{len(results)}, "
            f"всего слотов: {total_slots}, ошибок: {err_count}."
        )
        if err_count:
            self.stdout.write(self.style.WARNING(summary))
        else:
            self.stdout.write(self.style.SUCCESS(summary))
