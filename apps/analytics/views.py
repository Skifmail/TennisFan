"""Экран аналитики в панели платформы и приёмники присутствия/событий."""

from __future__ import annotations

import re
from typing import Any, Final

from django.conf import settings
from django.contrib import messages
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_safe
from loguru import logger

from apps.analytics import services
from apps.analytics.models import DeviceKind
from apps.analytics.tracking import (
    MAX_PATH_LENGTH,
    MAX_TITLE_LENGTH,
    analytics_enabled,
    consent_granted,
    device_kind,
    is_bot,
    is_flooding,
    mark_visit_as_tablet,
    record_client_pageview,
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
ONLINE_LIMIT: Final = 50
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
    summary = services.get_summary()
    chart_days = min(days, MAX_CHART_DAYS)

    history_rows: list[Any] = []
    history_key = str(request.GET.get("visitor", "")).strip()
    if history_key and not HISTORY_KEY_RE.fullmatch(history_key):
        history_key = ""
    if history_key:
        history_rows = services.visitor_history(history_key, limit=HISTORY_LIMIT)

    labels = dict(SELECTED_DAYS_OPTIONS)
    context = {
        "selected_days": days,
        "selected_label": labels[days],
        "day_options": [
            {"days": option_days, "label": option_label, "active": option_days == days}
            for option_days, option_label in SELECTED_DAYS_OPTIONS
        ],
        "online": services.get_online_snapshot(limit=ONLINE_LIMIT),
        "online_window_minutes": max(1, round(services.online_window_seconds() / 60)),
        "staff_tracked": bool(getattr(settings, "ANALYTICS_TRACK_STAFF", False)),
        "consent_required": bool(getattr(settings, "ANALYTICS_REQUIRE_CONSENT", True)),
        "summary": summary,
        "today": summary.period(1),
        "period_rows": [
            {"label": labels[stats.days], "stats": stats} for stats in summary.periods
        ],
        "has_unknown_uniques": any(stats.visitors is None for stats in summary.periods),
        "chart_points": summary.chart(chart_days),
        "chart_days": chart_days,
        "breakdown": services.get_breakdown(days),
        "retention_days": services.retention_days(),
        "history_key": history_key,
        "history_rows": history_rows,
        "history_limit": HISTORY_LIMIT,
    }
    return render(request, "analytics/dashboard.html", context)


@require_safe
def analytics_presence(request: HttpRequest) -> JsonResponse:
    """Принять heartbeat браузера и продлить визит посетителя.

    Args:
        request: GET-запрос с параметрами ``p`` (путь), ``t`` (заголовок),
            ``v=1`` (страница ещё не записана), ``r`` (источник для ``v=1``)
            и ``d=tablet`` (iPad).

    Returns:
        JsonResponse: Признак записи.
    """
    if not analytics_enabled():
        return JsonResponse({"ok": False}, status=404)
    if not consent_granted(request) or not should_track_user(request):
        return JsonResponse({"ok": False, "tracked": False}, status=403)
    user_agent = str(request.META.get("HTTP_USER_AGENT", ""))
    if is_bot(user_agent):
        return JsonResponse({"ok": False, "tracked": False}, status=403)
    if is_flooding(request):
        return JsonResponse({"ok": False}, status=429)

    path = str(request.GET.get("p") or "/")[:MAX_PATH_LENGTH]
    title = str(request.GET.get("t") or "")[:MAX_TITLE_LENGTH]
    recorded = False
    new_token: str | None = None
    try:
        if request.GET.get("v") == "1":
            recorded, new_token = record_client_pageview(
                request, path=path, title=title, referer=str(request.GET.get("r") or "")
            )
        if not recorded:
            user = request.user if request.user.is_authenticated else None
            visitor_key, new_token = resolve_visitor_key(request)
            touch_presence(
                visitor_key=visitor_key,
                user=user,
                is_staff=bool(getattr(user, "is_staff", False)),
                path=path,
                title=title,
                device=device_kind(user_agent),
            )
        if request.GET.get("d") == DeviceKind.TABLET:
            mark_visit_as_tablet(
                f"v{new_token}" if new_token else resolve_visitor_key(request)[0]
            )
    except Exception as exc:  # noqa: BLE001 - heartbeat не должен отдавать 500
        logger.warning("Analytics: визит не обновлён: {}", exc)
        return JsonResponse({"ok": False}, status=503)

    response = JsonResponse({"ok": True, "tracked": True})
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
    if is_flooding(request):
        return JsonResponse({"ok": False}, status=429)
    name = str(request.GET.get("e") or "").strip()
    path = str(request.GET.get("p") or "/")[:MAX_PATH_LENGTH]
    try:
        recorded, new_token = record_event(request, name, path)
    except Exception as exc:  # noqa: BLE001 - событие не должно отдавать 500
        logger.warning("Analytics: событие не записано: {}", exc)
        return JsonResponse({"ok": False}, status=503)

    response = JsonResponse({"ok": recorded}, status=200 if recorded else 400)
    if new_token is not None:
        set_visitor_cookie(response, new_token)
    return response
