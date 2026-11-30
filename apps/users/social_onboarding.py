"""Создание аккаунта непосредственно из подтверждённого профиля соцсети."""

from __future__ import annotations

from datetime import date

from django.core.exceptions import ValidationError
from django.http import HttpRequest

from .age import UNDERAGE_REGISTRATION_MESSAGE, registration_age_error
from .models import Player, SocialIdentity, User


def _validated_birth_date(identity: dict[str, str]) -> date:
    """Проверить дату рождения из соцсети до создания аккаунта.

    Args:
        identity: Подтверждённые данные внешнего профиля.

    Returns:
        Дата рождения, пригодная для регистрации.

    Raises:
        ValidationError: Возраст неизвестен, дата некорректна или игрок младше 14 лет.
    """
    raw = (identity.get("birth_date") or "").strip()
    if not raw:
        raise ValidationError(
            "Укажите дату рождения в профиле соцсети или зарегистрируйтесь "
            f"по email. {UNDERAGE_REGISTRATION_MESSAGE}"
        )
    try:
        birth_date = date.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError(
            "В соцсети указана некорректная дата рождения. "
            f"{UNDERAGE_REGISTRATION_MESSAGE}"
        ) from exc
    error = registration_age_error(birth_date)
    if error:
        raise ValidationError(error)
    return birth_date


def register_social_user(
    request: HttpRequest, provider: str, identity: dict[str, str]
) -> tuple[User, Player]:
    """Создать неподтверждённого игрока без вымышленных почты или уровня силы."""
    birth_date = _validated_birth_date(identity)
    user = User(
        email=identity.get("email", "").strip().lower() or None,
        first_name=identity.get("first_name", ""),
        last_name=identity.get("last_name", ""),
        phone=identity.get("phone", ""),
        email_verified=False,
    )
    user.set_unusable_password()
    user.save()
    player = Player.objects.create(
        user=user,
        birth_date=birth_date,
        gender=identity.get("gender", ""),
        city="",
        tennis_entry_level_set=False,
        total_points=0,
        hidden_rating=0,
        is_verified=False,
    )
    SocialIdentity.objects.create(
        user=user, provider=provider, subject=identity["subject"]
    )
    return user, player
