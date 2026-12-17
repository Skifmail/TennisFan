"""Аудит сайтов кортов и автоопределение виджетов онлайн-бронирования.

Запуск:
    python manage.py detect_court_schedule_sources
    python manage.py detect_court_schedule_sources --create
    python manage.py detect_court_schedule_sources --court-id 15 --create
    python manage.py detect_court_schedule_sources --url https://tennis-marfino.ru/
"""

from __future__ import annotations

from collections import Counter

from django.core.management.base import BaseCommand

from apps.courts.models import Court, CourtScheduleSource
from apps.courts.schedule.detector import detect_schedule_sources_for_url
from apps.courts.schedule.sync import sync_all_sources


class Command(BaseCommand):
    """Просканировать сайты кортов и найти виджеты FindSport, VivaCRM, YCLIENTS и др."""

    help = (
        "Проверить сайты активных кортов в базе, определить подключённые виджеты "
        "бронирования и (с флагом --create) создать записи CourtScheduleSource."
    )

    def add_arguments(self, parser) -> None:
        """Аргументы командной строки."""
        parser.add_argument(
            "--court-id",
            type=int,
            action="append",
            dest="court_ids",
            default=None,
            help="Проверить только указанный ID корта (можно передать несколько раз).",
        )
        parser.add_argument(
            "--url",
            type=str,
            default=None,
            help="Проверить один произвольный URL без обращения к базе кортов.",
        )
        parser.add_argument(
            "--create",
            action="store_true",
            help="Автоматически создать CourtScheduleSource для поддерживаемых виджетов.",
        )
        parser.add_argument(
            "--only-without-sources",
            action="store_true",
            help="Проверять только корты, у которых ещё нет ни одного источника расписания.",
        )
        parser.add_argument(
            "--sync",
            action="store_true",
            help="Сразу синхронизировать слоты для кортов, у которых созданы новые источники.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Ограничить количество проверяемых кортов.",
        )

    def handle(self, *args, **options) -> None:
        """Выполнить сканирование сайтов клубов."""
        single_url = (options.get("url") or "").strip()
        if single_url:
            detected = detect_schedule_sources_for_url(single_url)
            if not detected:
                self.stdout.write(f"На {single_url} известные виджеты не найдены.")
                return
            self.stdout.write(f"Найдено виджетов на {single_url}: {len(detected)}")
            for item in detected:
                status = "поддерживается" if item.supported else "инфо"
                self.stdout.write(
                    f"  - [{status}] {item.provider} | external_id={item.external_id} "
                    f"| config={item.config} | {item.note}"
                )
            return

        create_sources = bool(options.get("create"))
        only_without_sources = bool(options.get("only_without_sources"))
        sync_created = bool(options.get("sync"))
        court_ids = options.get("court_ids")
        limit = options.get("limit")

        qs = Court.objects.filter(is_active=True).exclude(website="").order_by("id")
        if only_without_sources:
            qs = qs.filter(schedule_sources__isnull=True)
        if court_ids:
            qs = qs.filter(pk__in=court_ids)
        if limit:
            qs = qs[: max(1, int(limit))]

        courts = list(qs)
        if not courts:
            self.stdout.write("Активных кортов с заполненным полем «Сайт» не найдено.")
            return

        self.stdout.write(f"Проверяем сайты кортов: {len(courts)}...")
        provider_stats: Counter[str] = Counter()
        created_count = 0
        created_court_ids: set[int] = set()
        matched_courts = 0

        for court in courts:
            detected = detect_schedule_sources_for_url(court.website)
            if not detected:
                continue
            matched_courts += 1
            for item in detected:
                provider_stats[item.provider] += 1
                badge = "SUPPORTED" if item.supported else "INFO"
                line = (
                    f"  [{badge}] #{court.pk} {court.name} ({court.city}) -> "
                    f"{item.provider}:{item.external_id} ({item.note})"
                )
                if create_sources and item.supported:
                    _, created = CourtScheduleSource.objects.get_or_create(
                        court=court,
                        provider=item.provider,
                        external_id=item.external_id,
                        defaults={
                            "booking_url": item.booking_url,
                            "config": item.config,
                            "is_enabled": True,
                        },
                    )
                    if created:
                        created_count += 1
                        created_court_ids.add(court.pk)
                        line += " [СОЗДАН]"
                    else:
                        line += " [уже есть]"
                self.stdout.write(line)

        stats_text = (
            ", ".join(f"{prov}: {cnt}" for prov, cnt in provider_stats.most_common())
            or "нет"
        )
        summary = (
            f"Итого: проверено кортов {len(courts)}, найдены виджеты у {matched_courts} "
            f"({stats_text})."
        )
        if create_sources:
            summary += f" Создано источников: {created_count}."
        if create_sources and sync_created and created_court_ids:
            sync_results = sync_all_sources(
                court_ids=sorted(created_court_ids),
                max_workers=4,
            )
            ok_sync = sum(1 for r in sync_results if r.ok)
            total_slots = sum(r.slots_count for r in sync_results if r.ok)
            summary += (
                f" Синхронизировано источников: {ok_sync}/{len(sync_results)}, "
                f"слотов: {total_slots}."
            )
        self.stdout.write(self.style.SUCCESS(summary))
