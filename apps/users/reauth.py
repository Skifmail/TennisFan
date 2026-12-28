"""Подтверждение владельца перед сменой способа входа."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

from django.core.cache import cache
from django.utils import timezone
from loguru import logger

from .models import User

RECENT_LOGIN: Final = timedelta(minutes=15)
PASSWORD_ATTEMPT_LIMIT: Final = 5
PASSWORD_ATTEMPT_WINDOW_SECONDS: Final = 15 * 60
EMAIL_CHANGE_LIMIT: Final = 5
EMAIL_CHANGE_WINDOW_SECONDS: Final = 60 * 60


def confirm_account_owner(user: User, password: str) -> str:
    """Проверить, что действие выполняет владелец, а не чужая открытая сессия.

    Аккаунт с паролем подтверждается паролем, без пароля — недавним входом
    через соцсеть.

    Args:
        user (User): Текущий пользователь.
        password (str): Введённый текущий пароль.

    Returns:
        str: Текст ошибки либо пустая строка, если владелец подтверждён.
    """
    if not user.has_usable_password():
        if user.last_login and timezone.now() - user.last_login <= RECENT_LOGIN:
            return ""
        return (
            "Для безопасности выйдите из аккаунта, снова войдите через соцсеть "
            "и повторите действие в течение 15 минут."
        )
    if not password:
        return "Введите текущий пароль от TennisFan."
    key = f"account-password-check:{user.pk}"
    if _limit_reached(key, PASSWORD_ATTEMPT_LIMIT):
        return "Слишком много попыток. Попробуйте через 15 минут."
    if user.check_password(password):
        return ""
    _count_attempt(key, PASSWORD_ATTEMPT_WINDOW_SECONDS)
    return "Неверный текущий пароль."


def email_change_allowed(user: User) -> bool:
    """Проверить, что адрес меняли не слишком часто: каждая смена шлёт письмо."""
    return not _limit_reached(f"account-email-change:{user.pk}", EMAIL_CHANGE_LIMIT)


def count_email_change(user: User) -> None:
    """Учесть состоявшуюся смену адреса."""
    _count_attempt(f"account-email-change:{user.pk}", EMAIL_CHANGE_WINDOW_SECONDS)


def _limit_reached(key: str, limit: int) -> bool:
    """Сравнить счётчик с пределом; недоступный кэш не блокирует владельца."""
    try:
        return int(cache.get(key) or 0) >= limit
    except Exception:
        logger.exception("Счётчик попыток недоступен")
        return False


def _count_attempt(key: str, window_seconds: int) -> None:
    """Увеличить счётчик в пределах окна."""
    try:
        if not cache.add(key, 1, timeout=window_seconds):
            cache.incr(key)
    except ValueError:
        cache.set(key, 1, timeout=window_seconds)
    except Exception:
        logger.exception("Счётчик попыток недоступен")
