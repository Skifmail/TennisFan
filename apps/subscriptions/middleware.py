"""
Поддерживает бессрочный бесплатный тариф на каждом запросе авторизованного пользователя.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final

from django.core.cache import cache
from django.http import HttpRequest, HttpResponse
from django.utils import timezone

from apps.subscriptions.services import ensure_current_subscription

SUBSCRIPTION_CHECK_CACHE_PREFIX: Final = "free_sub_checked:v1"
SUBSCRIPTION_CHECK_MAX_TTL: Final = 300


def invalidate_subscription_check_cache(user_id: int) -> None:
    """Сбросить кэш проверки актуальности подписки пользователя.

    Args:
        user_id: Идентификатор пользователя.
    """
    cache.delete(f"{SUBSCRIPTION_CHECK_CACHE_PREFIX}:{user_id}")


class FreeSubscriptionMiddleware:
    """Назначает Free новым пользователям и возвращает его после окончания платного тарифа."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated and getattr(user, "pk", None):
            cache_key = f"{SUBSCRIPTION_CHECK_CACHE_PREFIX}:{user.pk}"
            if not cache.get(cache_key):
                subscription = ensure_current_subscription(user)
                if subscription is not None:
                    ttl = SUBSCRIPTION_CHECK_MAX_TTL
                    if subscription.end_date is not None:
                        remaining = int(
                            (subscription.end_date - timezone.now()).total_seconds()
                        )
                        ttl = min(SUBSCRIPTION_CHECK_MAX_TTL, remaining)
                    if ttl > 15:
                        cache.set(cache_key, 1, timeout=ttl)
        return self.get_response(request)
