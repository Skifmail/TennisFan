"""Сервисы аналитики: онлайн, сводка по периодам и разрезы.

Как экран остаётся лёгким для базы:
- закрытые дни читаются из ``DailyStat`` (одна строка на сутки);
- живьём считаются только сегодня и вчера по маленьким таблицам;
- уникальные за период требуют сырых просмотров и считаются одним запросом;
- готовый снимок хранится в кэше пять минут, вживую запрашивается только онлайн.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Any, Final, TypeVar, cast

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db.models import (
    Count,
    DurationField,
    Exists,
    ExpressionWrapper,
    F,
    Max,
    Min,
    OuterRef,
    Q,
    QuerySet,
    Sum,
)
from django.db.models.functions import TruncDate
from django.utils import timezone
from loguru import logger

from apps.analytics.events import EVENT_LABELS
from apps.analytics.models import (
    AnalyticsEvent,
    DailyStat,
    DeviceKind,
    PageView,
    Presence,
)
from apps.core.models import LegalAcceptanceLog
from apps.users.presence import ONLINE_WINDOW_SECONDS as STAFF_ONLINE_SECONDS

SNAPSHOT_CACHE_SECONDS: Final = 300
CACHE_PREFIX: Final = "analytics:v2"
DEFAULT_ONLINE_WINDOW_SECONDS: Final = 300
DEFAULT_RETENTION_DAYS: Final = 90
#: Сегодня и вчера всегда считаются вживую: ночной архив мог ещё не выполниться.
LIVE_DAYS: Final = 2
PERIOD_DAYS: Final[tuple[int, ...]] = (1, 7, 30, 90, 365)
MIN_BAR_HEIGHT: Final = 6

#: Ключ авторизованного посетителя начинается с ``u``, гостя — с ``v``.
REGISTERED_KEY: Final = Q(visitor_key__startswith="u")
REGISTRATION_SOURCES: Final = ("registration", "social_auth")
REGISTRATION_LOG_GAP: Final = timedelta(hours=1)
DONATION_GUEST_PREFIX: Final = "donation-guest@"

T = TypeVar("T")


@dataclass(frozen=True)
class DayMetrics:
    """Показатели одних суток."""

    pageviews: int = 0
    visitors: int = 0
    registered_visitors: int = 0
    events: int = 0
    visits: int = 0
    duration_total_sec: int = 0

    @property
    def guest_visitors(self) -> int:
        """Вернуть число посетителей без входа в аккаунт.

        Returns:
            int: Уникальные гости за сутки.
        """
        return self.visitors - self.registered_visitors

    @property
    def avg_duration_sec(self) -> int:
        """Вернуть среднюю длительность визита.

        Returns:
            int: Секунды или 0, если визитов не было.
        """
        return _average(self.duration_total_sec, self.visits)


@dataclass(frozen=True)
class PeriodStats:
    """Сводные показатели за период.

    Уникальные равны ``None``, если часть периода старше срока хранения сырых
    просмотров: точное число уже нельзя узнать, а складывать дни неверно.
    """

    days: int
    pageviews: int
    visitors: int | None
    registered_visitors: int | None
    guest_visitors: int | None
    new_users: int
    events: int
    visits: int
    avg_duration_sec: int
    is_partial: bool


@dataclass(frozen=True)
class SiteSummary:
    """Согласованный снимок сводки и графика на один момент времени."""

    generated_at: datetime
    data_start: date | None
    periods: tuple[PeriodStats, ...]
    points: tuple[dict[str, Any], ...]

    def period(self, days: int) -> PeriodStats:
        """Вернуть показатели периода по его длине.

        Args:
            days: Количество дней из ``PERIOD_DAYS``.

        Returns:
            PeriodStats: Показатели периода.
        """
        return next(stats for stats in self.periods if stats.days == days)

    def chart(self, days: int) -> list[dict[str, Any]]:
        """Вернуть точки графика за последние дни с высотой столбцов.

        Args:
            days: Количество дней, включая сегодняшний.

        Returns:
            list[dict[str, Any]]: Точки от старых к новым, без дней до запуска сбора.
        """
        points = self.points[-days:]
        top = max((point["visitors"] for point in points), default=0)
        return [
            {**point, "height": _bar_height(point["visitors"], top)} for point in points
        ]


@dataclass(frozen=True)
class OnlineSnapshot:
    """Снимок посетителей, активных в последние минуты."""

    total: int
    registered: int
    guests: int
    staff: int
    sessions: list[Presence]


def _average(total: int, count: int) -> int:
    """Поделить с округлением, вернув 0 для пустого набора.

    Args:
        total: Сумма.
        count: Количество.

    Returns:
        int: Среднее значение.
    """
    return round(total / count) if count else 0


def _bar_height(value: int, top: int) -> int:
    """Рассчитать высоту столбца в процентах.

    Args:
        value: Значение дня.
        top: Максимум на графике.

    Returns:
        int: 0 для пустого дня, иначе не меньше ``MIN_BAR_HEIGHT``.
    """
    return max(MIN_BAR_HEIGHT, round(value / top * 100)) if value else 0


def _cached(key: str, build: Callable[[], T]) -> T:
    """Вернуть снимок из кэша или собрать его заново.

    Args:
        key: Имя снимка.
        build: Функция сборки.

    Returns:
        T: Снимок.
    """
    if getattr(settings, "TESTING", False):
        return build()
    cache_key = f"{CACHE_PREFIX}:{key}:{timezone.localdate():%Y%m%d}"
    try:
        cached = cache.get(cache_key)
    except Exception as exc:  # noqa: BLE001 - кэш не должен ломать отчёт
        logger.debug("Analytics: кэш недоступен: {}", exc)
        return build()
    if cached is not None:
        return cast(T, cached)
    value = build()
    try:
        cache.set(cache_key, value, SNAPSHOT_CACHE_SECONDS)
    except Exception as exc:  # noqa: BLE001 - кэш не должен ломать отчёт
        logger.debug("Analytics: кэш недоступен: {}", exc)
    return value


def retention_days() -> int:
    """Вернуть срок хранения сырых просмотров и событий.

    Returns:
        int: Количество дней.
    """
    value = getattr(settings, "ANALYTICS_RETENTION_DAYS", DEFAULT_RETENTION_DAYS)
    return max(1, int(value))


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


def get_online_snapshot(limit: int = 50) -> OnlineSnapshot:
    """Собрать снимок «кто сейчас онлайн».

    Args:
        limit: Максимальное число строк списка.

    Returns:
        OnlineSnapshot: Счётчики, последние визиты и число сотрудников на сайте.
    """
    now = timezone.now()
    threshold = now - timedelta(seconds=online_window_seconds())
    queryset = Presence.objects.filter(last_seen__gte=threshold)
    rows = list(queryset.select_related("user").order_by("-last_seen")[: limit + 1])
    # После полуночи у человека два визита подряд, показываем только последний.
    latest: dict[str, Presence] = {}
    for row in rows:
        latest.setdefault(row.visitor_key, row)
    total = len(latest)
    registered = sum(key.startswith("u") for key in latest)
    if len(rows) > limit:
        counts = queryset.order_by().aggregate(
            total=Count("visitor_key", distinct=True),
            registered=Count("visitor_key", distinct=True, filter=REGISTERED_KEY),
        )
        total, registered = counts["total"], counts["registered"]
    staff = (
        get_user_model()
        .objects.filter(
            Q(is_staff=True) | Q(is_superuser=True),
            last_seen_at__gte=now - timedelta(seconds=STAFF_ONLINE_SECONDS),
        )
        .count()
    )
    return OnlineSnapshot(
        total=total,
        registered=registered,
        guests=total - registered,
        staff=staff,
        sessions=list(latest.values())[:limit],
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


def _created_between(queryset: QuerySet[Any], start: date, end: date) -> QuerySet[Any]:
    """Отобрать записи по дню создания, включая обе границы.

    Args:
        queryset: Просмотры или события.
        start: Первый день.
        end: Последний день.

    Returns:
        QuerySet[Any]: Отфильтрованный набор.
    """
    return queryset.filter(
        created_at__gte=day_bounds(start)[0], created_at__lt=day_bounds(end)[1]
    )


def live_days(start: date, end: date) -> dict[date, DayMetrics]:
    """Посчитать показатели по дням из живых таблиц тремя запросами.

    Args:
        start: Первый день.
        end: Последний день включительно.

    Returns:
        dict[date, DayMetrics]: Показатели дней, в которых были данные.
    """
    by_day = TruncDate("created_at")
    result: dict[date, DayMetrics] = {
        row["local_day"]: DayMetrics(
            pageviews=row["views"],
            visitors=row["people"],
            registered_visitors=row["registered"],
        )
        for row in _created_between(PageView.objects.order_by(), start, end)
        .values(local_day=by_day)
        .annotate(
            views=Count("id"),
            people=Count("visitor_key", distinct=True),
            registered=Count("visitor_key", distinct=True, filter=REGISTERED_KEY),
        )
    }
    spent = ExpressionWrapper(
        F("last_seen") - F("first_seen"), output_field=DurationField()
    )
    for row in (
        Presence.objects.order_by()
        .filter(day__gte=start, day__lte=end)
        .values("day")
        .annotate(total=Count("id"), spent=Sum(spent))
    ):
        result[row["day"]] = replace(
            result.get(row["day"], DayMetrics()),
            visits=row["total"],
            duration_total_sec=max(0, int(row["spent"].total_seconds())),
        )
    for row in (
        _created_between(AnalyticsEvent.objects.order_by(), start, end)
        .values(local_day=by_day)
        .annotate(total=Count("id"))
    ):
        result[row["local_day"]] = replace(
            result.get(row["local_day"], DayMetrics()), events=row["total"]
        )
    return result


def day_stats(day: date) -> DayMetrics:
    """Посчитать показатели за конкретные сутки.

    Args:
        day: Календарная дата.

    Returns:
        DayMetrics: Показатели за сутки.
    """
    return live_days(day, day).get(day, DayMetrics())


def self_registrations() -> QuerySet[Any]:
    """Отобрать пользователей, которые зарегистрировались сами.

    Самостоятельная регистрация оставляет запись в журнале согласий. Аккаунты
    старше журнала проверить нельзя: из них исключаются только сотрудники и
    служебные записи.

    Returns:
        QuerySet[Any]: Пользователи без сотрудников, служебных и созданных в админке.
    """
    logs = LegalAcceptanceLog.objects.filter(source__in=REGISTRATION_SOURCES)
    log_started = logs.order_by().aggregate(first=Min("accepted_at"))["first"]
    confirmed = Exists(
        logs.filter(
            user_id=OuterRef("pk"),
            accepted_at__lte=OuterRef("date_joined") + REGISTRATION_LOG_GAP,
        )
    )
    origin = Q(confirmed)
    if log_started is not None:
        origin |= Q(date_joined__lt=log_started - REGISTRATION_LOG_GAP)
    else:
        origin = Q()
    return (
        get_user_model()
        .objects.order_by()
        .filter(origin, is_staff=False, is_superuser=False)
        .exclude(player__is_bye=True)
        .exclude(email__startswith=DONATION_GUEST_PREFIX)
    )


def _unique_visitors(today: date) -> dict[int, tuple[int, int]]:
    """Посчитать уникальных за все периоды одним проходом по просмотрам.

    Сначала база сворачивает просмотры до последнего визита каждого посетителя,
    затем считает, в какие периоды он попал.

    Args:
        today: Сегодняшняя дата.

    Returns:
        dict[int, tuple[int, int]]: Дни периода → (все уникальные, авторизованные).
    """
    oldest = min(max(PERIOD_DAYS), retention_days())
    starts = {
        days: day_bounds(today - timedelta(days=min(days, oldest) - 1))[0]
        for days in PERIOD_DAYS
    }
    aggregates: dict[str, Count] = {}
    for days, start in starts.items():
        recent = Q(last_view__gte=start)
        aggregates[f"all_{days}"] = Count("visitor_key", filter=recent)
        aggregates[f"registered_{days}"] = Count(
            "visitor_key", filter=recent & REGISTERED_KEY
        )
    row = (
        PageView.objects.order_by()
        .filter(created_at__gte=min(starts.values()))
        .values("visitor_key")
        .annotate(last_view=Max("created_at"))
        .aggregate(**aggregates)
    )
    return {days: (row[f"all_{days}"], row[f"registered_{days}"]) for days in starts}


def _archived_days(start: date, before: date) -> dict[date, DayMetrics]:
    """Прочитать итоги закрытых дней.

    Args:
        start: Первый день.
        before: День, начиная с которого данные считаются вживую.

    Returns:
        dict[date, DayMetrics]: Показатели по дням.
    """
    names = (
        "pageviews",
        "visitors",
        "registered_visitors",
        "events",
        "visits",
        "duration_total_sec",
    )
    return {
        row["date"]: DayMetrics(**{name: row[name] for name in names})
        for row in DailyStat.objects.filter(date__gte=start, date__lt=before)
        .order_by()
        .values("date", *names)
    }


def _registration_counts(today: date) -> dict[int, int]:
    """Посчитать самостоятельные регистрации за все периоды одним запросом.

    Args:
        today: Сегодняшняя дата.

    Returns:
        dict[int, int]: Дни периода → число регистраций.
    """
    starts = {
        days: day_bounds(today - timedelta(days=days - 1))[0] for days in PERIOD_DAYS
    }
    row = (
        self_registrations()
        .filter(date_joined__gte=min(starts.values()))
        .aggregate(
            **{
                f"days_{days}": Count("pk", filter=Q(date_joined__gte=start))
                for days, start in starts.items()
            }
        )
    )
    return {days: row[f"days_{days}"] for days in starts}


def build_summary() -> SiteSummary:
    """Собрать сводку по всем периодам и график одним согласованным снимком.

    Returns:
        SiteSummary: Показатели периодов, точки графика и дата начала сбора.
    """
    today = timezone.localdate()
    year_start = today - timedelta(days=max(PERIOD_DAYS) - 1)
    bounds = DailyStat.objects.filter(date__lt=today).aggregate(
        first=Min("date", filter=Q(pageviews__gt=0)), last=Max("date")
    )
    live_start = today - timedelta(days=LIVE_DAYS - 1)
    raw_start = today - timedelta(days=retention_days() - 1)
    # Дни, пропущенные ночной задачей, досчитываются по сырым данным.
    next_unsaved = (
        bounds["last"] + timedelta(days=1) if bounds["last"] is not None else raw_start
    )
    live_start = max(raw_start, min(live_start, next_unsaved))
    days_map = {
        **_archived_days(year_start, live_start),
        **live_days(live_start, today),
    }

    seen = [day for day, metrics in days_map.items() if metrics.pageviews]
    known = [*seen, *([bounds["first"]] if bounds["first"] else [])]
    data_start = min(known) if known else None
    uniques = _unique_visitors(today)
    registrations = _registration_counts(today)

    periods = []
    for days in PERIOD_DAYS:
        start = today - timedelta(days=days - 1)
        metrics = [value for day, value in days_map.items() if day >= start]
        has_all_raw = data_start is None or max(start, data_start) >= raw_start
        everyone, registered = uniques[days]
        visits = sum(value.visits for value in metrics)
        spent = sum(value.duration_total_sec for value in metrics)
        periods.append(
            PeriodStats(
                days=days,
                pageviews=sum(value.pageviews for value in metrics),
                visitors=everyone if has_all_raw else None,
                registered_visitors=registered if has_all_raw else None,
                guest_visitors=everyone - registered if has_all_raw else None,
                new_users=registrations[days],
                events=sum(value.events for value in metrics),
                visits=visits,
                avg_duration_sec=_average(spent, visits),
                is_partial=data_start is not None and data_start > start,
            )
        )

    chart_start = max(data_start or today, year_start)
    points = tuple(
        {
            "date": day,
            "label": f"{day:%d.%m}",
            "visitors": metrics.visitors,
            "pageviews": metrics.pageviews,
        }
        for day, metrics in (
            (day, days_map.get(day, DayMetrics()))
            for day in (
                chart_start + timedelta(days=offset)
                for offset in range((today - chart_start).days + 1)
            )
        )
    )
    return SiteSummary(
        generated_at=timezone.now(),
        data_start=data_start,
        periods=tuple(periods),
        points=points,
    )


def get_summary() -> SiteSummary:
    """Вернуть сводку из кэша, пересчитывая её не чаще раза в пять минут.

    Returns:
        SiteSummary: Снимок сводки.
    """
    return _cached("summary", build_summary)


def build_breakdown(days: int) -> dict[str, list[dict[str, Any]]]:
    """Собрать топы страниц, источников, устройств и событий за период.

    Args:
        days: Количество дней, включая сегодняшний.

    Returns:
        dict[str, list[dict[str, Any]]]: Готовые строки четырёх блоков.
    """
    today = timezone.localdate()
    start = today - timedelta(days=max(1, min(days, retention_days())) - 1)
    start_dt, end_dt = day_bounds(start)[0], day_bounds(today)[1]
    return {
        "pages": top_pages(start_dt, end_dt),
        "referers": top_referers(start_dt, end_dt),
        "devices": device_breakdown(start_dt, end_dt),
        "events": top_events(start_dt, end_dt),
    }


def get_breakdown(days: int) -> dict[str, list[dict[str, Any]]]:
    """Вернуть разрезы за период из кэша.

    Args:
        days: Количество дней, включая сегодняшний.

    Returns:
        dict[str, list[dict[str, Any]]]: Готовые строки четырёх блоков.
    """
    return _cached(f"breakdown:{days}", lambda: build_breakdown(days))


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
    return list(
        PageView.objects.filter(created_at__gte=start_dt, created_at__lt=end_dt)
        .values("path")
        .annotate(views=Count("id"), visitors=Count("visitor_key", distinct=True))
        .order_by("-views", "path")[:limit]
    )


def top_referers(
    start_dt: datetime, end_dt: datetime, limit: int = 10
) -> list[dict[str, Any]]:
    """Вернуть внешние источники переходов за интервал.

    Args:
        start_dt: Начало интервала.
        end_dt: Конец интервала (исключительно).
        limit: Максимум строк.

    Returns:
        list[dict[str, Any]]: Хост источника, переходы и посетители.
    """
    rows = (
        PageView.objects.filter(created_at__gte=start_dt, created_at__lt=end_dt)
        .exclude(referer_host="")
        .values("referer_host")
        .annotate(views=Count("id"), visitors=Count("visitor_key", distinct=True))
        .order_by("-views", "referer_host")[:limit]
    )
    return [
        {
            "host": row["referer_host"],
            "views": row["views"],
            "visitors": row["visitors"],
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
        list[dict[str, Any]]: Имя события, русская подпись и количество.
    """
    rows = (
        AnalyticsEvent.objects.filter(created_at__gte=start_dt, created_at__lt=end_dt)
        .values("name")
        .annotate(total=Count("id"))
        .order_by("-total", "name")[:limit]
    )
    return [
        {
            "name": row["name"],
            "label": EVENT_LABELS.get(row["name"], row["name"]),
            "total": row["total"],
        }
        for row in rows
    ]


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
