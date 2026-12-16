"""Синхронизация кэша свободных слотов кортов с внешними провайдерами."""

from __future__ import annotations

from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import requests
from django.db import transaction
from django.utils import timezone
from loguru import logger

from apps.courts.models import CourtAvailabilitySlot, CourtScheduleSource

from .providers import get_provider
from .types import SlotData

DEFAULT_SYNC_DAYS = 7
MAX_ERROR_LENGTH = 2000


@dataclass(frozen=True, slots=True)
class SyncResult:
    """Результат синхронизации одного источника расписания."""

    source_id: int
    court_name: str
    provider: str
    external_id: str
    ok: bool
    slots_count: int = 0
    error: str = ""


def _resolve_slot_is_indoor(
    slot: SlotData,
    source: CourtScheduleSource,
) -> bool | None:
    """Вычислить признак крытого корта для слота с приоритетом слот -> источник -> клуб."""
    if slot.is_indoor is not None:
        return slot.is_indoor
    if source.is_indoor is not None:
        return bool(source.is_indoor)
    court = source.court
    if court.is_indoor and not court.is_outdoor:
        return True
    if court.is_outdoor and not court.is_indoor:
        return False
    return None


def _resolve_slot_surface(slot: SlotData, source: CourtScheduleSource) -> str:
    """Вычислить отображаемое покрытие для слота."""
    if slot.surface:
        return slot.surface[:80]
    if source.surface_label:
        return str(source.surface_label)[:80]
    return str(source.court.surface or "")[:80]


def _deduplicate_slots(slots: Iterable[SlotData]) -> list[SlotData]:
    """Убрать дубликаты слотов по (date, start_minute, court_label), сохраняя максимум длительности."""
    by_key: dict[tuple[date, int, str], SlotData] = {}
    for slot in slots:
        key = (slot.date, int(slot.start_minute), (slot.court_label or "").strip())
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = slot
            continue
        best_max_dur = max(existing.max_duration_minutes, slot.max_duration_minutes)
        best_price = existing.price
        if slot.price is not None and (best_price is None or slot.price < best_price):
            best_price = slot.price
        by_key[key] = SlotData(
            date=existing.date,
            start_minute=existing.start_minute,
            duration_minutes=min(existing.duration_minutes, slot.duration_minutes),
            max_duration_minutes=best_max_dur,
            court_label=existing.court_label,
            price=best_price,
            is_indoor=(
                existing.is_indoor if existing.is_indoor is not None else slot.is_indoor
            ),
            surface=existing.surface or slot.surface,
        )
    return sorted(
        by_key.values(), key=lambda s: (s.date, s.start_minute, s.court_label)
    )


def _save_source_slots(
    source: CourtScheduleSource,
    slots: list[SlotData],
    *,
    synced_at: datetime,
) -> int:
    """Атомарно заменить кэш слотов источника в базе данных."""
    deduped = _deduplicate_slots(slots)
    objects = [
        CourtAvailabilitySlot(
            court_id=source.court_id,
            source_id=source.pk,
            date=slot.date,
            start_minute=int(slot.start_minute),
            duration_minutes=max(15, int(slot.duration_minutes)),
            max_duration_minutes=max(
                int(slot.duration_minutes),
                int(slot.max_duration_minutes),
            ),
            court_label=(slot.court_label or "")[:120],
            surface=_resolve_slot_surface(slot, source),
            is_indoor=_resolve_slot_is_indoor(slot, source),
            price=slot.price,
            synced_at=synced_at,
        )
        for slot in deduped
    ]
    with transaction.atomic():
        CourtAvailabilitySlot.objects.filter(source_id=source.pk).delete()
        if objects:
            CourtAvailabilitySlot.objects.bulk_create(objects, batch_size=500)
        CourtScheduleSource.objects.filter(pk=source.pk).update(
            last_synced_at=synced_at,
            last_slots_count=len(objects),
            last_error="",
            updated_at=synced_at,
        )
    source.last_synced_at = synced_at
    source.last_slots_count = len(objects)
    source.last_error = ""
    return len(objects)


def _record_source_error(
    source: CourtScheduleSource,
    error_message: str,
    *,
    now: datetime,
) -> None:
    """Сохранить текст последней ошибки источника без удаления ещё свежих слотов."""
    truncated = (error_message or "")[:MAX_ERROR_LENGTH]
    CourtScheduleSource.objects.filter(pk=source.pk).update(
        last_error=truncated,
        updated_at=now,
    )
    source.last_error = truncated


def _fetch_for_source(
    source: CourtScheduleSource,
    *,
    date_from: date,
    date_to: date,
    session: requests.Session | None = None,
) -> tuple[list[SlotData] | None, str]:
    """Выполнить HTTP-опрос провайдера для одного источника (без записи в БД)."""
    try:
        provider = get_provider(source.provider)
        slots = provider.fetch_slots(
            source,
            date_from=date_from,
            date_to=date_to,
            session=session,
        )
        return slots, ""
    except Exception as exc:  # noqa: BLE001 — ошибка одного клуба не должна ронять cron
        logger.warning(
            "Ошибка синхронизации расписания | source_id={} court={} provider={} ext={} err={}",
            source.pk,
            source.court.name,
            source.provider,
            source.external_id,
            exc,
        )
        return None, str(exc)


def sync_source(
    source: CourtScheduleSource,
    *,
    days: int = DEFAULT_SYNC_DAYS,
    now: datetime | None = None,
    session: requests.Session | None = None,
) -> SyncResult:
    """Синхронизировать расписание одного источника и обновить кэш слотов в БД.

    Args:
        source: Запись ``CourtScheduleSource`` (желательно с ``select_related("court")``).
        days: Горизонт загрузки в днях начиная с сегодняшней даты (по умолчанию 7).
        now: Фиксированное время синхронизации (для тестов).
        session: Необязательная HTTP-сессия.

    Returns:
        SyncResult: Итог синхронизации источника.
    """
    sync_now = now or timezone.now()
    horizon = max(1, min(int(days), 30))
    date_from = timezone.localdate(sync_now)
    date_to = date_from + timedelta(days=horizon - 1)

    slots, error_msg = _fetch_for_source(
        source,
        date_from=date_from,
        date_to=date_to,
        session=session,
    )
    if slots is None:
        _record_source_error(source, error_msg, now=sync_now)
        return SyncResult(
            source_id=source.pk,
            court_name=source.court.name,
            provider=source.provider,
            external_id=source.external_id,
            ok=False,
            slots_count=0,
            error=error_msg,
        )

    saved_count = _save_source_slots(source, slots, synced_at=sync_now)
    logger.info(
        "Синхронизировано расписание | source_id={} court={} provider={} slots={}",
        source.pk,
        source.court.name,
        source.provider,
        saved_count,
    )
    return SyncResult(
        source_id=source.pk,
        court_name=source.court.name,
        provider=source.provider,
        external_id=source.external_id,
        ok=True,
        slots_count=saved_count,
    )


def sync_all_sources(
    *,
    days: int = DEFAULT_SYNC_DAYS,
    provider: str | None = None,
    court_ids: list[int] | None = None,
    source_ids: list[int] | None = None,
    max_workers: int = 4,
    now: datetime | None = None,
) -> list[SyncResult]:
    """Синхронизировать все активные источники расписания кортов.

    HTTP-запросы выполняются параллельно в пуле потоков, а запись в БД —
    последовательно в основном потоке, чтобы исключить утечки соединений Django ORM.

    Args:
        days: Горизонт загрузки в днях.
        provider: Опциональный фильтр по коду провайдера.
        court_ids: Опциональный список ID кортов.
        source_ids: Опциональный список ID источников.
        max_workers: Количество потоков для сетевых запросов (1 — последовательно).
        now: Фиксированное время синхронизации (для тестов).

    Returns:
        list[SyncResult]: Список результатов по каждому источнику.
    """
    sync_now = now or timezone.now()
    horizon = max(1, min(int(days), 30))
    date_from = timezone.localdate(sync_now)
    date_to = date_from + timedelta(days=horizon - 1)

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
    if not sources:
        return []

    workers = max(1, min(int(max_workers), len(sources)))
    fetched: dict[int, tuple[list[SlotData] | None, str]] = {}

    if workers == 1:
        for source in sources:
            fetched[source.pk] = _fetch_for_source(
                source,
                date_from=date_from,
                date_to=date_to,
            )
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {
                pool.submit(
                    _fetch_for_source,
                    source,
                    date_from=date_from,
                    date_to=date_to,
                ): source
                for source in sources
            }
            for future in as_completed(future_map):
                source = future_map[future]
                try:
                    fetched[source.pk] = future.result()
                except Exception as exc:  # noqa: BLE001
                    fetched[source.pk] = (None, str(exc))

    results: list[SyncResult] = []
    for source in sources:
        slots, error_msg = fetched.get(source.pk, (None, "Нет результата опроса"))
        if slots is None:
            _record_source_error(source, error_msg, now=sync_now)
            results.append(
                SyncResult(
                    source_id=source.pk,
                    court_name=source.court.name,
                    provider=source.provider,
                    external_id=source.external_id,
                    ok=False,
                    slots_count=0,
                    error=error_msg,
                )
            )
            continue
        saved_count = _save_source_slots(source, slots, synced_at=sync_now)
        results.append(
            SyncResult(
                source_id=source.pk,
                court_name=source.court.name,
                provider=source.provider,
                external_id=source.external_id,
                ok=True,
                slots_count=saved_count,
            )
        )

    # Удаляем устаревшие слоты прошедших дней, оставшиеся у отключённых источников.
    CourtAvailabilitySlot.objects.filter(date__lt=date_from).delete()
    return results
