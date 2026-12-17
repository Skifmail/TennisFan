"""
Context processors for users app.
"""

from dataclasses import replace
from typing import Any

from django.core.cache import cache

from .models import Notification
from .nav_counters import NavEventCounters, get_nav_event_counters

UNREAD_NOTIFICATIONS_CACHE_KEY_PREFIX = "unread_notifications_count"
NAV_EVENT_COUNTERS_CACHE_KEY_PREFIX = "nav_event_counters:v1"
NAV_EVENT_COUNTERS_CACHE_TTL = 30
USER_IS_COACH_CACHE_KEY_PREFIX = "user_is_coach:v1"
USER_IS_COACH_CACHE_TTL = 120


def invalidate_unread_notifications_cache(user_id: int) -> None:
    """Сбросить кэш счётчика непрочитанных уведомлений пользователя.

    Args:
        user_id: ID пользователя, для которого нужно обновить бейдж в шапке.
    """
    cache.delete(f"{UNREAD_NOTIFICATIONS_CACHE_KEY_PREFIX}:{user_id}")


def invalidate_nav_event_counters_cache(user_id: int) -> None:
    """Сбросить кэш счётчиков активных событий пользователя.

    Args:
        user_id: ID пользователя, для которого нужно пересчитать счётчики.
    """
    cache.delete(f"{NAV_EVENT_COUNTERS_CACHE_KEY_PREFIX}:{user_id}")


def invalidate_user_is_coach_cache(user_id: int) -> None:
    """Сбросить кэш признака «пользователь является тренером».

    Args:
        user_id: ID пользователя.
    """
    cache.delete(f"{USER_IS_COACH_CACHE_KEY_PREFIX}:{user_id}")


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

    Тяжёлая часть (подсчёт турниров, спаррингов, матчей, тренировок, кемпов и
    приглашений) кэшируется в Redis на 30 секунд, а счётчик непрочитанных
    уведомлений всегда подставляется свежим.

    Args:
        request: Текущий HTTP-запрос.

    Returns:
        dict[str, NavEventCounters]: Контекст со счётчиками по разделам ЛК.
    """
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        return {"nav_event_counters": NavEventCounters()}
    unread_count = get_unread_notifications_count(user)
    cache_key = f"{NAV_EVENT_COUNTERS_CACHE_KEY_PREFIX}:{user.id}"
    cached = cache.get(cache_key)
    if isinstance(cached, NavEventCounters):
        return {
            "nav_event_counters": replace(
                cached,
                notifications=max(0, int(unread_count)),
            )
        }
    counters = get_nav_event_counters(
        user,
        unread_notifications_count=0,
    )
    cache.set(cache_key, counters, timeout=NAV_EVENT_COUNTERS_CACHE_TTL)
    return {
        "nav_event_counters": replace(
            counters,
            notifications=max(0, int(unread_count)),
        )
    }


def user_is_coach(request: Any) -> dict[str, bool]:
    """Добавить флаг ``user_is_coach`` для шаблонов (с кэшем на 2 минуты)."""
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        return {"user_is_coach": False}
    cache_key = f"{USER_IS_COACH_CACHE_KEY_PREFIX}:{user.id}"
    cached = cache.get(cache_key)
    if cached is not None:
        return {"user_is_coach": bool(cached)}
    from apps.training.models import Coach

    is_coach = Coach.objects.filter(user=user).exists()
    cache.set(cache_key, is_coach, timeout=USER_IS_COACH_CACHE_TTL)
    return {"user_is_coach": is_coach}
