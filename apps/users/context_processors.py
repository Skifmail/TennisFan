"""
Context processors for users app.
"""

from typing import Any

from django.core.cache import cache

from .models import Notification
from .nav_counters import NavEventCounters, get_nav_event_counters

UNREAD_NOTIFICATIONS_CACHE_KEY_PREFIX = "unread_notifications_count"


def invalidate_unread_notifications_cache(user_id: int) -> None:
    """Сбросить кэш счётчика непрочитанных уведомлений пользователя.

    Args:
        user_id: ID пользователя, для которого нужно обновить бейдж в шапке.
    """
    cache.delete(f"{UNREAD_NOTIFICATIONS_CACHE_KEY_PREFIX}:{user_id}")


def get_unread_notifications_count(user: Any) -> int:
    """Получить количество непрочитанных видимых уведомлений пользователя.

    Args:
        user: Текущий пользователь запроса.

    Returns:
        int: Число непрочитанных уведомлений (0 для анонимного пользователя).
    """
    if not user or not getattr(user, "is_authenticated", False):
        return 0
    cache_key = f"{UNREAD_NOTIFICATIONS_CACHE_KEY_PREFIX}:{user.id}"
    count = cache.get_or_set(
        cache_key,
        lambda: Notification.objects.filter(
            user=user,
            is_read=False,
            is_visible=True,
        ).count(),
        timeout=30,
    )
    return int(count or 0)


def unread_notifications(request: Any) -> dict[str, int]:
    """Добавить число непрочитанных уведомлений пользователя в контекст шаблона."""
    return {
        "unread_notifications_count": get_unread_notifications_count(
            getattr(request, "user", None)
        )
    }


def nav_event_counters(request: Any) -> dict[str, NavEventCounters]:
    """Добавить счётчики активных событий и уведомлений для панели навигации.

    Args:
        request: Текущий HTTP-запрос.

    Returns:
        dict[str, NavEventCounters]: Контекст со счётчиками по разделам ЛК.
    """
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        return {"nav_event_counters": NavEventCounters()}
    unread_count = get_unread_notifications_count(user)
    return {
        "nav_event_counters": get_nav_event_counters(
            user,
            unread_notifications_count=unread_count,
        )
    }


def user_is_coach(request):
    """Add user_is_coach flag for templates (e.g. hide «Стать тренером» if already coach)."""
    if not request.user.is_authenticated:
        return {"user_is_coach": False}
    from apps.training.models import Coach

    return {"user_is_coach": Coach.objects.filter(user=request.user).exists()}
