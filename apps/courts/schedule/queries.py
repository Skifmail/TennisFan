"""Запросы и подготовка данных онлайн-расписания для каталога и карточки корта."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.db.models import Q, QuerySet
from django.utils import timezone

from apps.courts.models import Court, CourtAvailabilitySlot, CourtScheduleSource

DEFAULT_SCHEDULE_FRESHNESS_MINUTES = 90
DEFAULT_CATALOG_HORIZON_DAYS = 7

TIME_BUCKET_CHOICES: tuple[tuple[str, str], ...] = (
    ("any", "Любое время"),
    ("morning", "Утро (до 12:00)"),
    ("day", "День (12:00–17:00)"),
    ("evening", "Вечер (после 17:00)"),
)

DURATION_CHOICES: tuple[tuple[int, str], ...] = (
    (60, "От 1 часа"),
    (90, "От 1,5 часов"),
    (120, "От 2 часов"),
)

_RU_WEEKDAYS_SHORT = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
_RU_MONTHS_GEN = (
    "",
    "янв",
    "фев",
    "мар",
    "апр",
    "мая",
    "июн",
    "июл",
    "авг",
    "сен",
    "окт",
    "ноя",
    "дек",
)


def get_freshness_cutoff(*, now: datetime | None = None) -> datetime:
    """Вернуть границу свежести слотов: более старые кэши скрываются из выдачи."""
    current = now or timezone.now()
    minutes = int(
        getattr(
            settings,
            "COURT_SCHEDULE_FRESHNESS_MINUTES",
            DEFAULT_SCHEDULE_FRESHNESS_MINUTES,
        )
        or DEFAULT_SCHEDULE_FRESHNESS_MINUTES
    )
    return current - timedelta(minutes=max(5, minutes))


def format_minutes_hhmm(minutes: int) -> str:
    """Отформатировать минуты от начала дня в строку «ЧЧ:ММ»."""
    hours, mins = divmod(int(minutes), 60)
    return f"{hours:02d}:{mins:02d}"


def format_duration_ru(minutes: int) -> str:
    """Отформатировать длительность в человекочитаемый русский вид (1 ч, 1,5 ч, 2 ч)."""
    total = int(minutes)
    if total <= 0:
        return ""
    if total % 60 == 0:
        hours = total // 60
        return f"{hours} ч"
    if total % 30 == 0 and total > 60:
        hours_float = total / 60
        return f"{hours_float:.1f}".replace(".", ",") + " ч"
    return f"{total} мин"


def format_price_ru(price: Decimal | None) -> str:
    """Отформатировать цену аренды («2 500 ₽/ч») либо вернуть пустую строку."""
    if price is None:
        return ""
    rounded = int(price.quantize(Decimal("1")))
    formatted = f"{rounded:,}".replace(",", "\u00a0")
    return f"{formatted}\u00a0₽/ч"


def format_synced_ago(
    synced_at: datetime | None,
    *,
    now: datetime | None = None,
) -> str:
    """Сформировать подпись давности обновления («обновлено 4 мин назад»)."""
    if synced_at is None:
        return ""
    current = now or timezone.now()
    delta_sec = max(0, int((current - synced_at).total_seconds()))
    if delta_sec < 60:
        return "обновлено только что"
    minutes = delta_sec // 60
    if minutes < 60:
        return f"обновлено {minutes}\u00a0мин назад"
    hours = minutes // 60
    return f"обновлено {hours}\u00a0ч назад"


def format_ru_date_short(target: date, *, today: date) -> str:
    """Короткая подпись даты («Сегодня, 16 дек», «Завтра, 17 дек», «Пт, 18 дек»)."""
    day_month = f"{target.day} {_RU_MONTHS_GEN[target.month]}"
    if target == today:
        return f"Сегодня, {day_month}"
    if target == today + timedelta(days=1):
        return f"Завтра, {day_month}"
    return f"{_RU_WEEKDAYS_SHORT[target.weekday()]}, {day_month}"


def get_schedule_date_options(
    *,
    days: int = DEFAULT_CATALOG_HORIZON_DAYS,
    now: datetime | None = None,
) -> list[dict[str, str]]:
    """Вернуть список опций выбора даты для фильтра расписания."""
    today = timezone.localdate(now or timezone.now())
    options: list[dict[str, str]] = [
        {"value": "any", "label": "Ближайшие дни"},
    ]
    for offset in range(max(1, days)):
        day = today + timedelta(days=offset)
        options.append(
            {
                "value": day.isoformat(),
                "label": format_ru_date_short(day, today=today),
            }
        )
    return options


def parse_schedule_date_param(
    raw: str | None,
    *,
    days: int = DEFAULT_CATALOG_HORIZON_DAYS,
    now: datetime | None = None,
) -> tuple[str, date | None]:
    """Разобрать GET-параметр даты расписания (``any`` или ``YYYY-MM-DD``)."""
    cleaned = (raw or "").strip().lower()
    if not cleaned or cleaned == "any":
        return "any", None
    today = timezone.localdate(now or timezone.now())
    max_day = today + timedelta(days=max(1, days) + 7)
    try:
        parsed = date.fromisoformat(cleaned)
    except ValueError:
        return "any", None
    if parsed < today or parsed > max_day:
        return "any", None
    return parsed.isoformat(), parsed


def parse_time_bucket_param(raw: str | None) -> str:
    """Разобрать GET-параметр интервала времени суток."""
    allowed = {code for code, _ in TIME_BUCKET_CHOICES}
    cleaned = (raw or "").strip().lower()
    return cleaned if cleaned in allowed else "any"


def parse_min_duration_param(raw: str | None) -> int:
    """Разобрать GET-параметр минимальной длительности аренды (в минутах)."""
    allowed = {val for val, _ in DURATION_CHOICES}
    try:
        parsed = int((raw or "").strip())
    except (TypeError, ValueError):
        return 60
    return parsed if parsed in allowed else 60


def fresh_slots_queryset(
    *,
    now: datetime | None = None,
    target_date: date | None = None,
    time_bucket: str = "any",
    min_duration: int = 60,
    horizon_days: int = DEFAULT_CATALOG_HORIZON_DAYS,
) -> QuerySet[CourtAvailabilitySlot]:
    """Вернуть QuerySet актуальных, ещё не начавшихся свободных слотов по фильтрам.

    Args:
        now: Текущий момент времени.
        target_date: Конкретная дата либо None (диапазон от сегодня на ``horizon_days``).
        time_bucket: ``any``, ``morning``, ``day`` или ``evening``.
        min_duration: Минимальная доступная длительность подряд (мин).
        horizon_days: Горизонт в днях при ``target_date=None``.

    Returns:
        QuerySet[CourtAvailabilitySlot]: Отфильтрованные свежие слоты.
    """
    current = now or timezone.now()
    local_dt = timezone.localtime(current)
    today = local_dt.date()
    current_minute = local_dt.hour * 60 + local_dt.minute
    cutoff = get_freshness_cutoff(now=current)

    qs = CourtAvailabilitySlot.objects.select_related("source", "court").filter(
        source__is_enabled=True,
        court__is_active=True,
        synced_at__gte=cutoff,
    )

    if target_date is not None:
        qs = qs.filter(date=target_date)
        if target_date == today:
            qs = qs.filter(start_minute__gte=current_minute)
    else:
        max_date = today + timedelta(days=max(1, horizon_days) - 1)
        qs = qs.filter(date__gte=today, date__lte=max_date).filter(
            Q(date__gt=today) | Q(date=today, start_minute__gte=current_minute)
        )

    if time_bucket == "morning":
        qs = qs.filter(start_minute__lt=720)
    elif time_bucket == "day":
        qs = qs.filter(start_minute__gte=720, start_minute__lt=1020)
    elif time_bucket == "evening":
        qs = qs.filter(start_minute__gte=1020)

    if min_duration and min_duration > 30:
        qs = qs.filter(max_duration_minutes__gte=min_duration)

    return qs.order_by("date", "start_minute", "court_label", "id")


def format_courts_short_ru(count: int) -> str:
    """Склонить количество кортов для бейджа слота («1 корт», «2 корта», «5 кортов»)."""
    n = abs(int(count)) % 100
    n1 = n % 10
    if 11 <= n <= 19:
        word = "кортов"
    elif n1 == 1:
        word = "корт"
    elif 2 <= n1 <= 4:
        word = "корта"
    else:
        word = "кортов"
    return f"{count}\u00a0{word}"


def _group_day_slots(
    slots: list[CourtAvailabilitySlot],
    *,
    today: date,
) -> list[dict[str, Any]]:
    """Сгруппировать слоты одного клуба за один день по времени старта ``start_minute``."""
    by_start: dict[int, list[CourtAvailabilitySlot]] = defaultdict(list)
    for slot in slots:
        by_start[int(slot.start_minute)].append(slot)

    grouped: list[dict[str, Any]] = []
    for start_min in sorted(by_start.keys()):
        items = by_start[start_min]
        prices = [s.price for s in items if s.price is not None]
        min_price = min(prices) if prices else None
        max_dur = max(int(s.max_duration_minutes) for s in items)
        min_step = min(int(s.duration_minutes) for s in items)
        court_labels: list[str] = []
        for s in items:
            lbl = (s.court_label or "").strip()
            if lbl and lbl not in court_labels:
                court_labels.append(lbl)
        surfaces = sorted({s.surface for s in items if s.surface})
        booking_url = ""
        for s in items:
            resolved = s.source.resolved_booking_url
            if resolved:
                booking_url = resolved
                break
        slot_date = items[0].date
        courts_count = len(items)
        if courts_count == 1 and court_labels:
            courts_summary = court_labels[0]
        else:
            courts_summary = format_courts_short_ru(courts_count)
        grouped.append(
            {
                "date_iso": slot_date.isoformat(),
                "date_label": format_ru_date_short(slot_date, today=today),
                "start_minute": start_min,
                "start_time": format_minutes_hhmm(start_min),
                "end_time": format_minutes_hhmm(start_min + max(60, min_step)),
                "max_duration_minutes": max_dur,
                "max_duration_label": format_duration_ru(max_dur),
                "price": min_price,
                "price_display": format_price_ru(min_price),
                "courts_count": courts_count,
                "courts_summary": courts_summary,
                "court_labels": court_labels,
                "court_labels_joined": ", ".join(court_labels),
                "surface": ", ".join(surfaces),
                "booking_url": booking_url,
            }
        )
    return grouped


def build_catalog_schedule_summaries(
    court_ids: list[int],
    *,
    target_date: date | None = None,
    time_bucket: str = "any",
    min_duration: int = 60,
    now: datetime | None = None,
    preview_limit: int = 8,
) -> dict[int, dict[str, Any]]:
    """Собрать компактные сводки свободных слотов для карточек каталога за 1 SQL-запрос.

    Args:
        court_ids: Список ID кортов на текущей странице каталога.
        target_date: Выбранная дата либо None (покажем ближайший день со слотами).
        time_bucket: Фильтр времени суток.
        min_duration: Минимальная длительность аренды.
        now: Текущее время.
        preview_limit: Сколько чипов времени показать на карточке до «+N».

    Returns:
        dict[int, dict[str, Any]]: Карта ``court_id -> сводка слотов``.
    """
    if not court_ids:
        return {}
    current = now or timezone.now()
    today = timezone.localdate(current)
    slots = list(
        fresh_slots_queryset(
            now=current,
            target_date=target_date,
            time_bucket=time_bucket,
            min_duration=min_duration,
        ).filter(court_id__in=court_ids)
    )
    if not slots:
        return {}

    slots_by_court: dict[int, list[CourtAvailabilitySlot]] = defaultdict(list)
    for slot in slots:
        slots_by_court[slot.court_id].append(slot)

    summaries: dict[int, dict[str, Any]] = {}
    for cid, c_slots in slots_by_court.items():
        # Если дата не выбрана, показываем ближайший день, в который есть окна.
        display_date = target_date or min(s.date for s in c_slots)
        day_slots = [s for s in c_slots if s.date == display_date]
        grouped = _group_day_slots(day_slots, today=today)
        latest_sync = max(s.synced_at for s in c_slots)
        all_prices = [s.price for s in c_slots if s.price is not None]
        min_price = min(all_prices) if all_prices else None
        booking_url = ""
        for s in day_slots:
            resolved = s.source.resolved_booking_url
            if resolved:
                booking_url = resolved
                break
        if not booking_url:
            booking_url = c_slots[0].court.website or ""

        summaries[cid] = {
            "display_date_iso": display_date.isoformat(),
            "display_date_label": format_ru_date_short(display_date, today=today),
            "slots": grouped[:preview_limit],
            "extra_count": max(0, len(grouped) - preview_limit),
            "total_day_slots": len(grouped),
            "total_week_slots": len({(s.date, s.start_minute) for s in c_slots}),
            "price_min_display": format_price_ru(min_price),
            "synced_ago": format_synced_ago(latest_sync, now=current),
            "booking_url": booking_url,
        }
    return summaries


def build_court_detail_schedule(
    court: Court,
    *,
    selected_date: date | None = None,
    days: int = DEFAULT_CATALOG_HORIZON_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Сформировать данные интерактивного блока онлайн-расписания на странице корта.

    Args:
        court: Модель корта.
        selected_date: Изначально выбранная дата (если передана в query-параметре).
        days: Количество дней в табах расписания.
        now: Текущее время.

    Returns:
        dict[str, Any]: Структура для рендера блока расписания в ``courts/detail.html``.
    """
    current = now or timezone.now()
    today = timezone.localdate(current)
    cutoff = get_freshness_cutoff(now=current)

    enabled_sources = list(
        CourtScheduleSource.objects.filter(court=court, is_enabled=True).order_by("id")
    )
    if not enabled_sources:
        return {"has_schedule": False}

    # Берём все свежие слоты этого корта на ближайшие N дней.
    fresh_slots = list(
        fresh_slots_queryset(
            now=current,
            target_date=None,
            time_bucket="any",
            min_duration=30,
            horizon_days=days,
        ).filter(court=court)
    )

    # Показываем блок, если есть свежие слоты или хотя бы один источник недавно успешно обновился.
    synced_times = [
        src.last_synced_at
        for src in enabled_sources
        if src.last_synced_at is not None and src.last_synced_at >= cutoff
    ]
    if not fresh_slots and not synced_times:
        return {"has_schedule": False}

    latest_sync = (
        max([s.synced_at for s in fresh_slots] + synced_times)
        if (fresh_slots or synced_times)
        else None
    )
    booking_url = ""
    for src in enabled_sources:
        resolved = src.resolved_booking_url
        if resolved:
            booking_url = resolved
            break
    if not booking_url:
        booking_url = court.website or ""

    slots_by_day: dict[date, list[CourtAvailabilitySlot]] = defaultdict(list)
    for slot in fresh_slots:
        slots_by_day[slot.date].append(slot)

    # Определяем активную вкладку: запрошенная дата -> первый день со слотами -> сегодня.
    day_list = [today + timedelta(days=offset) for offset in range(max(1, days))]
    active_date = selected_date if selected_date in day_list else None
    if active_date is None:
        for d in day_list:
            if slots_by_day.get(d):
                active_date = d
                break
    if active_date is None:
        active_date = today

    day_tabs: list[dict[str, Any]] = []
    for d in day_list:
        grouped = _group_day_slots(slots_by_day.get(d, []), today=today)
        day_tabs.append(
            {
                "date_iso": d.isoformat(),
                "label": format_ru_date_short(d, today=today),
                "weekday": _RU_WEEKDAYS_SHORT[d.weekday()],
                "day_num": str(d.day),
                "month_short": _RU_MONTHS_GEN[d.month],
                "slots": grouped,
                "slots_count": len(grouped),
                "is_active": d == active_date,
            }
        )

    all_prices = [s.price for s in fresh_slots if s.price is not None]
    min_price = min(all_prices) if all_prices else None

    return {
        "has_schedule": True,
        "days": day_tabs,
        "active_date_iso": active_date.isoformat(),
        "total_slots": sum(tab["slots_count"] for tab in day_tabs),
        "price_min_display": format_price_ru(min_price),
        "synced_ago": format_synced_ago(latest_sync, now=current),
        "booking_url": booking_url,
    }
