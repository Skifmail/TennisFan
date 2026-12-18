"""Шаблонные фильтры аналитики: человекочитаемые длительности."""

from __future__ import annotations

from django import template

register = template.Library()


@register.filter
def duration_ru(value: object) -> str:
    """Отформатировать длительность в секундах по-русски.

    Args:
        value: Число секунд.

    Returns:
        str: Строка вида «12 мин 5 с», «2 ч 3 мин» или «0 с».
    """
    try:
        total = max(0, int(float(value)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "—"
    if total < 60:
        return f"{total} с"
    minutes, seconds = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} мин" if seconds == 0 else f"{minutes} мин {seconds} с"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} ч" if minutes == 0 else f"{hours} ч {minutes} мин"
    days, hours = divmod(hours, 24)
    return f"{days} д {hours} ч" if hours else f"{days} д"


@register.filter
def seconds_ago_ru(value: object) -> str:
    """Отформатировать «сколько секунд назад» по-русски.

    Args:
        value: Число секунд с последней активности.

    Returns:
        str: «только что», «30 с назад», «5 мин назад» и т.п.
    """
    try:
        total = max(0, int(float(value)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "—"
    if total < 10:
        return "только что"
    if total < 60:
        return f"{total} с назад"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes} мин назад"
    hours = minutes // 60
    return f"{hours} ч назад"
