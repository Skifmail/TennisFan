"""Экран аналитики в панели платформы и приёмники присутствия/событий."""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any, Final

from django.contrib import messages
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_safe
from loguru import logger

from apps.analytics import services
from apps.analytics.tracking import (
    analytics_enabled,
    consent_granted,
    device_kind,
    record_event,
    resolve_visitor_key,
    set_visitor_cookie,
    should_track_user,
    touch_presence,
)

SELECTED_DAYS_OPTIONS: Final = (
    (1, "Сегодня"),
    (7, "7 дней"),
    (30, "30 дней"),
    (90, "90 дней"),
    (365, "Год"),
)
DEFAULT_SELECTED_DAYS: Final = 30
MAX_CHART_DAYS: Final = 90
HISTORY_LIMIT: Final = 100
HISTORY_KEY_RE: Final = re.compile(r"[uv][0-9a-f]{32}|u\d+")


def _is_platform_admin(user: Any) -> bool:
    """Проверить права на просмотр аналитики.

    Args:
        user: Объект пользователя запроса.

    Returns:
        bool: True для staff или superuser.
    """
    return bool(
        getattr(user, "is_staff", False) or getattr(user, "is_superuser", False)
    )


def _parse_days(request: HttpRequest) -> int:
    """Разобрать выбранный период из query-параметра.

    Args:
        request: Текущий запрос.

    Returns:
        int: Количество дней из допустимого набора.
    """
    raw = request.GET.get("days", "")
    if raw.isdigit():
        value = int(raw)
        if value in {days for days, _ in SELECTED_DAYS_OPTIONS}:
            return value
    return DEFAULT_SELECTED_DAYS


@require_safe
def analytics_dashboard(request: HttpRequest) -> HttpResponse:
    """Показать экран поведенческой аналитики для администраторов.

    Args:
        request: Текущий HTTP-запрос.

    Returns:
        HttpResponse: Страница аналитики или редирект с сообщением об ошибке.
    """
    if not _is_platform_admin(request.user):
        messages.error(request, "Доступ к аналитике есть только у администратора.")
        return redirect("home")

    days = _parse_days(request)
    today = timezone.localdate()
    start_day = today - timedelta(days=days - 1)
    start_dt, _ = services.day_bounds(start_day)
    _, end_dt = services.day_bounds(today)

    period_rows = [
        {
            "days": option_days,
            "label": option_label,
            "stats": services.range_stats(option_days),
        }
        for option_days, option_label in SELECTED_DAYS_OPTIONS
    ]
    chart_days = min(days, MAX_CHART_DAYS)
    chart_points = services.daily_series(chart_days)

    history_rows: list[Any] = []
    history_key = str(request.GET.get("visitor", "")).strip()
    if history_key and not HISTORY_KEY_RE.fullmatch(history_key):
        history_key = ""
    if history_key:
        history_rows = services.visitor_history(history_key, limit=HISTORY_LIMIT)

    context = {
        "selected_days": days,
        "selected_label": dict(SELECTED_DAYS_OPTIONS).get(days, "30 дней"),
        "day_options": [
            {"days": option_days, "label": option_label, "active": option_days == days}
            for option_days, option_label in SELECTED_DAYS_OPTIONS
        ],
        "online": services.get_online_snapshot(limit=50),
        "online_window_minutes": max(1, round(services.online_window_seconds() / 60)),
        "period_rows": period_rows,
        "chart_points": chart_points,
        "chart_days": chart_days,
        "top_pages": services.top_pages(start_dt, end_dt),
        "top_referers": services.top_referers(start_dt, end_dt),
        "top_events": services.top_events(start_dt, end_dt),
        "devices": services.device_breakdown(start_dt, end_dt),
        "history_key": history_key,
        "history_rows": history_rows,
        "history_limit": HISTORY_LIMIT,
    }
    return render(request, "analytics/dashboard.html", context)


@require_safe
def analytics_presence(request: HttpRequest) -> JsonResponse:
    """Принять heartbeat браузера и продлить присутствие посетителя.

    Args:
        request: GET-запрос с параметрами ``p`` (путь) и ``t`` (заголовок).

    Returns:
        JsonResponse: Признак записи и текущее число онлайн.
    """
    if not analytics_enabled():
        return JsonResponse({"ok": False}, status=404)
    if not consent_granted(request) or not should_track_user(request):
        return JsonResponse({"ok": False, "tracked": False}, status=403)

    path = str(request.GET.get("p") or "/")[:512]
    title = str(request.GET.get("t") or "")[:200]
    user = request.user if request.user.is_authenticated else None
    visitor_key, new_token = resolve_visitor_key(request)
    try:
        touch_presence(
            visitor_key=visitor_key,
            user=user,
            is_staff=bool(user is not None and getattr(user, "is_staff", False)),
            path=path,
            title=title,
            device=device_kind(str(request.META.get("HTTP_USER_AGENT", ""))),
            increment=False,
        )
    except Exception as exc:  # noqa: BLE001 - heartbeat не должен отдавать 500
        logger.debug("Analytics: присутствие не обновлено: {}", exc)
        return JsonResponse({"ok": False}, status=503)

    response = JsonResponse(
        {"ok": True, "tracked": True, "online": services.online_count()}
    )
    if new_token is not None:
        set_visitor_cookie(response, new_token)
    return response


@require_safe
def analytics_event(request: HttpRequest) -> JsonResponse:
    """Принять пользовательское событие (клик по data-analytics).

    Args:
        request: GET-запрос с параметрами ``e`` (событие) и ``p`` (страница).

    Returns:
        JsonResponse: Результат записи.
    """
    if not analytics_enabled():
        return JsonResponse({"ok": False}, status=404)
    name = str(request.GET.get("e") or "").strip()
    path = str(request.GET.get("p") or "/")[:512]
    try:
        recorded, new_token = record_event(request, name, path)
    except Exception as exc:  # noqa: BLE001 - событие не должно отдавать 500
        logger.debug("Analytics: событие не записано: {}", exc)
        return JsonResponse({"ok": False}, status=503)

    response = JsonResponse({"ok": recorded}, status=200 if recorded else 400)
    if new_token is not None:
        set_visitor_cookie(response, new_token)
    return response
