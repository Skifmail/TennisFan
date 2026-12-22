"""Шаблонные теги навигации раздела «Пользователи / Игроки» в Django Admin."""

from __future__ import annotations

from typing import Any

from django import template

register = template.Library()

_USERS_SIDEBAR_ORDER: dict[str, int] = {
    "Player": 10,
    "PlayerCRM": 20,
    "Notification": 30,
}


@register.filter
def order_users_models(
    app_dict: dict[str, Any] | list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Упорядочить пункты меню «Пользователи», ставя единый раздел «Игроки» первым.

    Args:
        app_dict: Словарь приложения Django Admin или список моделей.

    Returns:
        Отсортированный список моделей без устаревшего пункта «Пользователи».
    """
    if isinstance(app_dict, list):
        models_list = list(app_dict)
    else:
        models_list = list(app_dict.get("models") or [])
        if app_dict.get("app_label") != "users":
            return models_list

    filtered = [
        item for item in models_list if str(item.get("object_name") or "") != "User"
    ]
    return sorted(
        filtered,
        key=lambda item: (
            _USERS_SIDEBAR_ORDER.get(str(item.get("object_name") or ""), 999),
            str(item.get("name") or ""),
        ),
    )
