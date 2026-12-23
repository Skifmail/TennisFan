"""Пересборка визитов и дневных итогов по сырым просмотрам.

До этой миграции строка присутствия жила несколько дней подряд, и среднее время
на сайте получалось в часах и сутках. Сырые просмотры верны, поэтому визиты
восстанавливаются по ним: пауза больше 30 минут или полночь начинают новый визит.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from typing import Any

from django.db import migrations
from django.utils import timezone

VISIT_IDLE_GAP = timedelta(minutes=30)
BATCH_SIZE = 1000


def rebuild_visits(apps: Any, schema_editor: Any) -> None:
    """Собрать визиты заново и исправить среднее время за прошлые дни.

    Args:
        apps: Реестр исторических моделей.
        schema_editor: Редактор схемы (не используется).
    """
    page_view = apps.get_model("analytics", "PageView")
    presence = apps.get_model("analytics", "Presence")
    daily_stat = apps.get_model("analytics", "DailyStat")
    today = timezone.localdate()
    first_kept_day = today - timedelta(days=1)

    visits: list[dict[str, Any]] = []
    rows = (
        page_view.objects.order_by("visitor_key", "created_at")
        .values("visitor_key", "user_id", "is_staff", "created_at", "path", "device")
        .iterator(chunk_size=BATCH_SIZE)
    )
    for row in rows:
        moment = row["created_at"]
        day = timezone.localdate(moment)
        last = visits[-1] if visits else None
        same_day = (
            last is not None
            and last["visitor_key"] == row["visitor_key"]
            and last["day"] == day
        )
        if same_day and moment - last["last_seen"] <= VISIT_IDLE_GAP:
            last["last_seen"] = moment
            last["current_path"] = row["path"]
            last["pageviews"] += 1
            continue
        visits.append(
            {
                "visitor_key": row["visitor_key"],
                "user_id": row["user_id"],
                "is_staff": row["is_staff"],
                "day": day,
                "number": last["number"] + 1 if same_day else 1,
                "first_seen": moment,
                "last_seen": moment,
                "current_path": row["path"],
                "device": row["device"],
                "pageviews": 1,
            }
        )

    presence.objects.all().delete()
    presence.objects.bulk_create(
        [presence(**visit) for visit in visits if visit["day"] >= first_kept_day],
        batch_size=BATCH_SIZE,
    )

    totals: dict[Any, list[int]] = defaultdict(lambda: [0, 0])
    for visit in visits:
        spent = (visit["last_seen"] - visit["first_seen"]).total_seconds()
        totals[visit["day"]][0] += 1
        totals[visit["day"]][1] += int(spent)
    # Прежнее среднее время неверно за все дни, поэтому обнуляется и без визитов.
    for stat in daily_stat.objects.all():
        count, spent_total = totals.get(stat.date, (0, 0))
        stat.visits = count
        stat.duration_total_sec = spent_total
        stat.avg_duration_sec = round(spent_total / count) if count else 0
        stat.save(update_fields=["visits", "duration_total_sec", "avg_duration_sec"])


def clear_visits(apps: Any, schema_editor: Any) -> None:
    """Очистить визиты при откате: прежняя схема допускала строку на посетителя.

    Args:
        apps: Реестр исторических моделей.
        schema_editor: Редактор схемы (не используется).
    """
    apps.get_model("analytics", "Presence").objects.all().delete()


class Migration(migrations.Migration):
    """Исправляет данные, накопленные до учёта визитов."""

    dependencies = [("analytics", "0002_visits")]

    operations = [migrations.RunPython(rebuild_visits, clear_visits)]
