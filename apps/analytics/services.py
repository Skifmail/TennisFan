"""Сервисы аналитики: онлайн-снимок, периоды, топы и дневные срезы."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Final, cast

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db.models import Count, Q
from django.utils import timezone
from loguru import logger

from apps.analytics.models import (
    AnalyticsEvent,
    DailyStat,
    DeviceKind,
    PageView,
    Presence,
)

PERIOD_CACHE_SECONDS: Final = 300
DEFAULT_ONLINE_WINDOW_SECONDS: Final = 300


@dataclass(frozen=True)
class PeriodStats:
    """Сводные метрики за интервал времени."""

    pageviews: int
    visitors: int
    registered_visitors: int
    guest_visitors: int
    new_users: int
    events: int
    avg_duration_sec: int


@dataclass(frozen=True)
class OnlineSnapshot:
    """Снимок посетителей, активных в последние минуты."""

    total: int
    registered: int
    guests: int
    sessions: list[Presence]
    window_seconds: int


def online_window_seconds() -> int:
    """Вернуть окно присутствия из настроек.

    Returns:
        int: Окно в секундах, в течение которого посетитель считается онлайн.
    """
    return int(
        getattr(
            settings, "ANALYTICS_ONLINE_WINDOW_SECONDS", DEFAULT_ONLINE_WINDOW_SECONDS
        )
    )


def online_threshold(now: datetime | None = None) -> datetime:
    """Вернуть момент, раньше которого сессия уже не считается активной.

    Args:
        now: Опорное время (по умолчанию текущее).

    Returns:
        datetime: Граница активности.
    """
    moment = now or timezone.now()
    return moment - timedelta(seconds=online_window_seconds())


def online_count() -> int:
    """Посчитать количество посетителей онлайн.

    Returns:
        int: Число активных сессий в окне присутствия.
    """
    return int(Presence.objects.filter(last_seen__gte=online_threshold()).count())


def get_online_snapshot(limit: int = 50) -> OnlineSnapshot:
    """Собрать снимок «кто сейчас онлайн» с разбивкой на гостей и пользователей.

    Args:
        limit: Максимальное число строк списка сессий.

    Returns:
        OnlineSnapshot: Счётчики и последние активные сессии.
    """
    threshold = online_threshold()
    queryset = Presence.objects.filter(last_seen__gte=threshold).select_related("user")
    aggregated = queryset.aggregate(
        total=Count("id"),
        registered=Count("id", filter=Q(user__isnull=False)),
    )
    total = int(aggregated["total"] or 0)
    registered = int(aggregated["registered"] or 0)
    sessions = list(queryset[:limit])
    return OnlineSnapshot(
        total=total,
        registered=registered,
        guests=total - registered,
        sessions=sessions,
        window_seconds=online_window_seconds(),
    )


def day_bounds(day: date) -> tuple[datetime, datetime]:
    """Вернуть границы локальных суток в aware-времени.

    Args:
        day: Календарная дата.

    Returns:
        tuple[datetime, datetime]: Начало суток включительно и начало следующих.
    """
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(day, time.min), tz)
    end = timezone.make_aware(datetime.combine(day + timedelta(days=1), time.min), tz)
    return start, end


def _average_session_duration(start_dt: datetime, end_dt: datetime) -> int:
    """Посчитать среднее время активной сессии по таблице присутствия.

    Таблица присутствия хранит только текущие сессии, поэтому метрика
    приближённая и используется как ориентир «сколько времени проводят».

    Args:
        start_dt: Начало интервала.
        end_dt: Конец интервала (исключительно).

    Returns:
        int: Среднее время сессии в секундах.
    """
    rows = Presence.objects.filter(
        last_seen__gte=start_dt, last_seen__lt=end_dt
    ).values_list("first_seen", "last_seen")
    durations = [
        max(0, int((last_seen - first_seen).total_seconds()))
        for first_seen, last_seen in rows
    ]
    if not durations:
        return 0
    return round(sum(durations) / len(durations))


def period_stats(
    start_dt: datetime, end_dt: datetime, *, use_cache: bool = False
) -> PeriodStats:
    """Посчитать метрики за интервал по сырым просмотрам и событиям.

    Args:
        start_dt: Начало интервала включительно.
        end_dt: Конец интервала исключительно.
        use_cache: Использовать ли короткий кэш для экрана аналитики.

    Returns:
        PeriodStats: Просмотры, уникальные посетители, гости и т.д.
    """
    cache_key = f"analytics:period:{start_dt.isoformat()}:{end_dt.isoformat()}"
    use_cache = use_cache and not bool(getattr(settings, "TESTING", False))
    if use_cache:
        try:
            cached = cache.get(cache_key)
        except Exception as exc:  # noqa: BLE001 - кэш не должен ломать отчёт
            logger.debug("Analytics: кэш недоступен: {}", exc)
            cached = None
        if isinstance(cached, PeriodStats):
            return cached

    user_model = get_user_model()
    pageviews = PageView.objects.filter(
        created_at__gte=start_dt, created_at__lt=end_dt
    ).aggregate(
        pageviews=Count("id"),
        visitors=Count("visitor_key", distinct=True),
        registered=Count("user", distinct=True),
        guests=Count("visitor_key", distinct=True, filter=Q(user__isnull=True)),
    )
    stats = PeriodStats(
        pageviews=int(pageviews["pageviews"] or 0),
        visitors=int(pageviews["visitors"] or 0),
        registered_visitors=int(pageviews["registered"] or 0),
        guest_visitors=int(pageviews["guests"] or 0),
        new_users=user_model.objects.filter(
            date_joined__gte=start_dt, date_joined__lt=end_dt
        ).count(),
        events=AnalyticsEvent.objects.filter(
            created_at__gte=start_dt, created_at__lt=end_dt
        ).count(),
        avg_duration_sec=_average_session_duration(start_dt, end_dt),
    )
    if use_cache:
        try:
            cache.set(cache_key, stats, PERIOD_CACHE_SECONDS)
        except Exception as exc:  # noqa: BLE001 - кэш не должен ломать отчёт
            logger.debug("Analytics: кэш недоступен: {}", exc)
    return stats


def day_stats(day: date) -> PeriodStats:
    """Посчитать метрики за конкретные сутки.

    Args:
        day: Календарная дата.

    Returns:
        PeriodStats: Метрики за сутки.
    """
    start_dt, end_dt = day_bounds(day)
    return period_stats(start_dt, end_dt)


def range_stats(days: int) -> PeriodStats:
    """Посчитать метрики за последние N дней, включая сегодняшний.

    Args:
        days: Количество дней (1 — только сегодня).

    Returns:
        PeriodStats: Метрики за период.
    """
    today = timezone.localdate()
    start_day = today - timedelta(days=max(1, days) - 1)
    start_dt, _ = day_bounds(start_day)
    _, end_dt = day_bounds(today)
    return period_stats(start_dt, end_dt, use_cache=True)


def daily_series(days: int) -> list[dict[str, Any]]:
    """Подготовить данные для графика по дням.

    Прошлые дни берутся из дневных срезов (быстро), сегодняшний — считается
    вживую, чтобы график не отставал от онлайна.

    Args:
        days: Количество дней, включая сегодняшний.

    Returns:
        list[dict[str, Any]]: Точки с датой, подписью, значениями и высотой.
    """
    today = timezone.localdate()
    start_day = today - timedelta(days=max(1, days) - 1)
    rollup_by_date = {
        row.date: row
        for row in DailyStat.objects.filter(date__gte=start_day, date__lt=today)
    }
    raw_points: list[dict[str, Any]] = []
    for offset in range(days):
        day = start_day + timedelta(days=offset)
        if day == today:
            live = day_stats(day)
            visitors, pageviews = live.visitors, live.pageviews
        else:
            row = rollup_by_date.get(day)
            visitors = int(row.visitors) if row else 0
            pageviews = int(row.pageviews) if row else 0
        raw_points.append(
            {
                "date": day,
                "label": f"{day:%d.%m}",
                "visitors": visitors,
                "pageviews": pageviews,
            }
        )
    max_visitors = max((point["visitors"] for point in raw_points), default=0)
    for point in raw_points:
        visitors = point["visitors"]
        point["height"] = (
            0
            if not visitors or not max_visitors
            else max(6, round(visitors / max_visitors * 100))
        )
        point["title"] = (
            f"{point['label']}: {visitors} посетителей, {point['pageviews']} просмотров"
        )
    return raw_points


def top_pages(
    start_dt: datetime, end_dt: datetime, limit: int = 15
) -> list[dict[str, Any]]:
    """Вернуть самые посещаемые страницы за интервал.

    Args:
        start_dt: Начало интервала.
        end_dt: Конец интервала (исключительно).
        limit: Максимум строк.

    Returns:
        list[dict[str, Any]]: Путь, просмотры и уникальные посетители.
    """
    rows = (
        PageView.objects.filter(created_at__gte=start_dt, created_at__lt=end_dt)
        .values("path")
        .annotate(views=Count("id"), visitors=Count("visitor_key", distinct=True))
        .order_by("-views")[:limit]
    )
    return [
        {
            "path": row["path"],
            "views": int(row["views"]),
            "visitors": int(row["visitors"]),
        }
        for row in rows
    ]


def top_referers(
    start_dt: datetime, end_dt: datetime, limit: int = 10
) -> list[dict[str, Any]]:
    """Вернуть внешние источники переходов за интервал.

    Args:
        start_dt: Начало интервала.
        end_dt: Конец интервала (исключительно).
        limit: Максимум строк.

    Returns:
        list[dict[str, Any]]: Хост источника, просмотры и посетители.
    """
    rows = (
        PageView.objects.filter(created_at__gte=start_dt, created_at__lt=end_dt)
        .exclude(referer_host="")
        .values("referer_host")
        .annotate(views=Count("id"), visitors=Count("visitor_key", distinct=True))
        .order_by("-views")[:limit]
    )
    return [
        {
            "host": row["referer_host"],
            "views": int(row["views"]),
            "visitors": int(row["visitors"]),
        }
        for row in rows
    ]


def top_events(
    start_dt: datetime, end_dt: datetime, limit: int = 15
) -> list[dict[str, Any]]:
    """Вернуть самые частые пользовательские события за интервал.

    Args:
        start_dt: Начало интервала.
        end_dt: Конец интервала (исключительно).
        limit: Максимум строк.

    Returns:
        list[dict[str, Any]]: Имя события и количество.
    """
    rows = (
        AnalyticsEvent.objects.filter(created_at__gte=start_dt, created_at__lt=end_dt)
        .values("name")
        .annotate(total=Count("id"))
        .order_by("-total")[:limit]
    )
    return [{"name": row["name"], "total": int(row["total"])} for row in rows]


def device_breakdown(start_dt: datetime, end_dt: datetime) -> list[dict[str, Any]]:
    """Вернуть распределение просмотров по типам устройств.

    Args:
        start_dt: Начало интервала.
        end_dt: Конец интервала (исключительно).

    Returns:
        list[dict[str, Any]]: Подпись устройства, просмотры и доля в процентах.
    """
    labels = dict(DeviceKind.choices)
    rows = list(
        PageView.objects.filter(created_at__gte=start_dt, created_at__lt=end_dt)
        .values("device")
        .annotate(views=Count("id"))
        .order_by("-views")
    )
    total = sum(int(row["views"]) for row in rows) or 1
    return [
        {
            "label": labels.get(row["device"], row["device"]),
            "views": int(row["views"]),
            "share": round(int(row["views"]) / total * 100),
        }
        for row in rows
    ]


def visitor_history(visitor_key: str, limit: int = 100) -> list[PageView]:
    """Вернуть последние просмотры конкретного посетителя.

    Args:
        visitor_key: Ключ посетителя.
        limit: Максимум записей.

    Returns:
        list[PageView]: Просмотры от новых к старым.
    """
    return list(
        PageView.objects.filter(visitor_key=visitor_key)
        .select_related("user")
        .order_by("-created_at")[:limit]
    )


def refresh_daily_stat(day: date) -> DailyStat:
    """Пересчитать и сохранить дневной срез за дату.

    Args:
        day: Календарная дата.

    Returns:
        DailyStat: Сохранённая запись среза.
    """
    stats = day_stats(day)
    stat = DailyStat.objects.update_or_create(
        date=day,
        defaults={
            "pageviews": stats.pageviews,
            "visitors": stats.visitors,
            "registered_visitors": stats.registered_visitors,
            "guest_visitors": stats.guest_visitors,
            "new_users": stats.new_users,
            "events": stats.events,
            "avg_duration_sec": stats.avg_duration_sec,
        },
    )
    return cast(DailyStat, stat[0])
