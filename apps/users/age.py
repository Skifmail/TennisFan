"""Общая проверка возраста при регистрации игрока."""

from __future__ import annotations

from datetime import date
from typing import Final

from django.utils import timezone

MIN_REGISTRATION_AGE: Final = 14
UNDERAGE_REGISTRATION_MESSAGE: Final = (
    "до 14 лет игроки регистрируются через профиль родителя."
)
MISSING_BIRTH_DATE_MESSAGE: Final = "Укажите дату рождения."


def age_on(birth_date: date, reference: date | None = None) -> int:
    """Вернуть полный возраст на указанную дату.

    Args:
        birth_date: Дата рождения.
        reference: Дата отсчёта; по умолчанию сегодняшний день.

    Returns:
        Полное число исполнившихся лет.
    """
    today = reference or timezone.localdate()
    years = today.year - birth_date.year
    if (today.month, today.day) < (birth_date.month, birth_date.day):
        years -= 1
    return years


def registration_age_error(
    birth_date: date | None,
    *,
    reference: date | None = None,
    missing_message: str = MISSING_BIRTH_DATE_MESSAGE,
) -> str | None:
    """Проверить дату рождения и вернуть сообщение об ошибке либо ``None``.

    Args:
        birth_date: Дата рождения из формы или профиля соцсети.
        reference: Дата отсчёта; по умолчанию сегодняшний день.
        missing_message: Сообщение для отсутствующей даты рождения.

    Returns:
        Сообщение об ошибке либо ``None``, если регистрация разрешена.
    """
    if birth_date is None:
        return missing_message
    today = reference or timezone.localdate()
    if birth_date > today:
        return "Дата рождения не может быть в будущем."
    if age_on(birth_date, today) < MIN_REGISTRATION_AGE:
        return UNDERAGE_REGISTRATION_MESSAGE
    return None
