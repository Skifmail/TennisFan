"""Архив аналитики: итоги закрытых дней и границы хранения."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from typing import Final

from django.conf import settings
from django.db.models import Count, Max, Min
from django.db.models.functions import TruncDate
from django.utils import timezone

from apps.analytics.models import DailyStat, Presence
from apps.analytics.services import (
    LIVE_DAYS,
    DayMetrics,
    day_bounds,
    live_days,
    retention_days,
    self_registrations,
)

DEFAULT_PRESENCE_RETENTION_HOURS: Final = 48


def _first_raw_day() -> date:
    """Вернуть первый день, сырые просмотры которого хранятся целиком.

    Returns:
        date: Граница, раньше которой пересчёт невозможен.
    """
    today: date = timezone.localdate()
    return today - timedelta(days=retention_days() - 1)


def archive_days(start: date, end: date) -> int:
    """Сохранить итоги дней в ``DailyStat``.

    Время визитов уже закрытых дней не затирается: их строки могли быть удалены.
    Дни старше срока хранения сырых данных не трогаются: пересчитать их не по чему.

    Args:
        start: Первый день.
        end: Последний день включительно.

    Returns:
        int: Количество сохранённых дней.
    """
    start = max(start, _first_raw_day())
    if start > end:
        return 0
    metrics = live_days(start, end)
    saved = {
        row["date"]: row
        for row in DailyStat.objects.filter(date__gte=start, date__lte=end).values(
            "date", "visits", "duration_total_sec"
        )
    }
    registrations: dict[date, int] = {
        row["local_day"]: row["total"]
        for row in self_registrations()
        .filter(
            date_joined__gte=day_bounds(start)[0], date_joined__lt=day_bounds(end)[1]
        )
        .values(local_day=TruncDate("date_joined"))
        .annotate(total=Count("pk"))
    }
    rows = []
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        value = metrics.get(day, DayMetrics())
        if not value.visits and day in saved:
            value = replace(
                value,
                visits=saved[day]["visits"],
                duration_total_sec=saved[day]["duration_total_sec"],
            )
        rows.append(
            DailyStat(
                date=day,
                pageviews=value.pageviews,
                visitors=value.visitors,
                registered_visitors=value.registered_visitors,
                guest_visitors=value.guest_visitors,
                new_users=registrations.get(day, 0),
                events=value.events,
                visits=value.visits,
                duration_total_sec=value.duration_total_sec,
                avg_duration_sec=value.avg_duration_sec,
            )
        )
    DailyStat.objects.bulk_create(
        rows,
        update_conflicts=True,
        unique_fields=["date"],
        update_fields=[
            "pageviews",
            "visitors",
            "registered_visitors",
            "guest_visitors",
            "new_users",
            "events",
            "visits",
            "duration_total_sec",
            "avg_duration_sec",
        ],
    )
    return len(rows)


def archive_closed_days() -> int:
    """Сохранить все закрытые дни, которых ещё нет в архиве или есть визиты.

    Returns:
        int: Количество сохранённых дней.
    """
    today = timezone.localdate()
    yesterday = today - timedelta(days=1)
    last_saved = DailyStat.objects.filter(date__lt=today).aggregate(last=Max("date"))[
        "last"
    ]
    first_visit = Presence.objects.aggregate(first=Min("day"))["first"]
    starts = [yesterday if last_saved is None else last_saved + timedelta(days=1)]
    if first_visit is not None:
        starts.append(first_visit)
    return archive_days(min(starts), yesterday)


def oldest_visit_day() -> date:
    """Вернуть первый день, визиты которого ещё хранятся.

    Визиты удаляются целыми сутками, поэтому итоги дня всегда полные.

    Returns:
        date: Граница хранения визитов.
    """
    hours = int(
        getattr(
            settings,
            "ANALYTICS_PRESENCE_RETENTION_HOURS",
            DEFAULT_PRESENCE_RETENTION_HOURS,
        )
    )
    keep_days = max(LIVE_DAYS, hours // 24)
    today: date = timezone.localdate()
    return today - timedelta(days=keep_days - 1)
