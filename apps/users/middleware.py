"""Middleware фиксации времени последнего визита авторизованного пользователя."""

from __future__ import annotations

from collections.abc import Callable
from typing import Final

from django.http import HttpRequest, HttpResponse

from apps.users.presence import touch_user_last_seen

SKIP_PATH_PREFIXES: Final[tuple[str, ...]] = (
    "/static/",
    "/media/",
    "/health/",
    "/favicon.ico",
    "/robots.txt",
    "/sitemap.xml",
    "/sw.js",
    "/OneSignalSDK",
    "/admin/jsi18n/",
    "/notification-center/",
    "/support/feedback/unread-count/",
    "/support/admin/unread-count/",
)

VISIBLE_HEARTBEAT_PATH: Final[str] = "/api/analytics/presence/"


def is_eligible_activity_request(request: HttpRequest) -> bool:
    """Проверить, является ли запрос реальным действием пользователя, а не фоновым опросом.

    Отсекает статику, healthcheck-пробы и фоновые AJAX-таймеры непрочитанных
    сообщений, чтобы открытая в фоне вкладка не нагружала БД и не держала вечный «онлайн».

    Args:
        request: Входящий HTTP-запрос.

    Returns:
        ``True``, если запрос отражает реальное присутствие пользователя на сайте.
    """
    path = request.path or ""
    if path.startswith(SKIP_PATH_PREFIXES):
        return False

    if path == VISIBLE_HEARTBEAT_PATH:
        return True

    if path.startswith("/api/"):
        return False

    if request.method in ("GET", "HEAD"):
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return False
        accept = (request.headers.get("Accept") or "").strip().lower()
        if accept.startswith("application/json"):
            return False

    return True


class UserLastSeenMiddleware:
    """Обновляет ``User.last_seen_at`` при посещении страниц с защитой БД и уступкой cron."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        """Сохранить следующий обработчик цепочки middleware.

        Args:
            get_response: Следующий middleware или view-обработчик.
        """
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        """Отметить активность пользователя до рендера страницы (или сразу после входа).

        Args:
            request: Текущий HTTP-запрос.

        Returns:
            Ответ приложения.
        """
        if not is_eligible_activity_request(request):
            return self.get_response(request)

        pre_user = getattr(request, "user", None)
        was_authenticated = bool(
            pre_user is not None and getattr(pre_user, "is_authenticated", False)
        )
        if was_authenticated:
            touch_user_last_seen(pre_user)

        response = self.get_response(request)

        if not was_authenticated:
            post_user = getattr(request, "user", None)
            if post_user is not None and getattr(post_user, "is_authenticated", False):
                touch_user_last_seen(post_user)

        return response
