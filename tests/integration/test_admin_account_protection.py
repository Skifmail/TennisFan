"""Сотрудник без прав суперпользователя не управляет чужими служебными аккаунтами."""

from __future__ import annotations

import pytest
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse

from apps.users.models import Player, SkillLevel, User

pytestmark = pytest.mark.django_db


def _staff(*codenames: str) -> User:
    """Создать сотрудника с правами раздела users."""
    user = User.objects.create_user(email="limited@example.test", is_staff=True)
    user.user_permissions.set(
        Permission.objects.filter(
            content_type__app_label="users", codename__in=codenames
        )
    )
    return user


def _superuser() -> Player:
    """Создать суперпользователя с анкетой игрока."""
    user = User.objects.create_superuser(
        email="boss@example.test", password="Boss-pass-42"
    )
    return Player.objects.create(user=user)


def _player_payload(**extra: str) -> dict[str, str]:
    """Собрать обязательные поля карточки игрока."""
    return {
        "sport_profiles-TOTAL_FORMS": "0",
        "sport_profiles-INITIAL_FORMS": "0",
        "sport_profiles-MIN_NUM_FORMS": "0",
        "sport_profiles-MAX_NUM_FORMS": "1000",
        "country": "RU",
        "skill_level": SkillLevel.NOVICE,
        "ntrp_level": "1.50",
        "total_points": "0",
        "hidden_rating": "0",
        "matches_played": "0",
        "matches_won": "0",
        **extra,
    }


@pytest.mark.parametrize("target_is_admin", [False, True])
def test_verified_checkbox_in_list_keeps_account_data(
    client: Client, target_is_admin: bool
) -> None:
    """Галочка в списке меняет только подтверждение игрока."""
    editor = User.objects.create_superuser(email="editor@example.test")
    account = User.objects.create_user(
        email="kept@example.test",
        first_name="Анна",
        last_name="Белова",
        phone="+79990001122",
        is_staff=target_is_admin,
        is_superuser=target_is_admin,
    )
    player = Player.objects.create(user=account, is_verified=False)
    before = User.objects.filter(pk=account.pk).values().get()
    client.force_login(editor)

    response = client.post(
        reverse("admin:users_player_changelist"),
        {
            "form-TOTAL_FORMS": "1",
            "form-INITIAL_FORMS": "1",
            "form-MIN_NUM_FORMS": "0",
            "form-MAX_NUM_FORMS": "1000",
            "form-0-id": str(player.pk),
            "form-0-is_verified": "on",
            "_save": "Сохранить",
        },
        secure=True,
    )

    assert response.status_code == 302
    player.refresh_from_db()
    assert player.is_verified is True
    assert User.objects.filter(pk=account.pk).values().get() == before


def test_player_editor_cannot_change_superuser_email(client: Client) -> None:
    """Право на игроков не даёт сменить email администратора."""
    boss = _superuser()
    client.force_login(_staff("view_player", "change_player"))

    client.post(
        reverse("admin:users_player_change", args=[boss.pk]),
        _player_payload(email="attacker@example.test"),
        secure=True,
    )

    boss.user.refresh_from_db()
    assert boss.user.email == "boss@example.test"
    assert boss.user.is_active is True


def test_player_editor_can_still_change_regular_email(client: Client) -> None:
    """Обычного игрока сотрудник редактирует как раньше."""
    player = Player.objects.create(
        user=User.objects.create_user(email="old@example.test")
    )
    client.force_login(_staff("view_player", "change_player"))

    response = client.post(
        reverse("admin:users_player_change", args=[player.pk]),
        _player_payload(email="new@example.test", is_active="on"),
        secure=True,
    )

    assert response.status_code == 302
    player.user.refresh_from_db()
    assert player.user.email == "new@example.test"


def test_player_adder_cannot_take_existing_superuser(client: Client) -> None:
    """Через создание анкеты нельзя захватить системный аккаунт."""
    boss = User.objects.create_superuser(email="boss@example.test")
    client.force_login(_staff("view_player", "add_player"))

    client.post(
        reverse("admin:users_player_add"),
        _player_payload(
            existing_user=str(boss.pk), email="attacker@example.test", is_active="on"
        ),
        secure=True,
    )

    boss.refresh_from_db()
    assert boss.email == "boss@example.test"


def test_user_editor_cannot_make_self_superuser(client: Client) -> None:
    """Право change_user не позволяет выдать себе полный доступ."""
    staff = _staff("view_user", "change_user")
    client.force_login(staff)

    client.post(
        reverse("admin:users_user_change", args=[staff.pk]),
        {
            "email": "limited@example.test",
            "is_active": "on",
            "is_staff": "on",
            "is_superuser": "on",
        },
        secure=True,
    )

    staff.refresh_from_db()
    assert staff.is_superuser is False


def test_user_editor_cannot_reset_superuser_password(client: Client) -> None:
    """Сотрудник не может задать пароль суперпользователю."""
    boss = _superuser()
    client.force_login(_staff("view_user", "change_user"))

    response = client.post(
        reverse("admin:auth_user_password_change", args=[boss.user_id]),
        {
            "password1": "Stolen-pass-42",
            "password2": "Stolen-pass-42",
            "usable_password": "true",
        },
        secure=True,
    )

    assert response.status_code == 403
    boss.user.refresh_from_db()
    assert boss.user.check_password("Boss-pass-42")


@pytest.mark.parametrize("permission", ["view_player", "change_player"])
def test_bulk_block_never_hits_superuser(client: Client, permission: str) -> None:
    """Массовая блокировка не закрывает вход администратору."""
    boss = _superuser()
    client.force_login(_staff("view_player", permission))

    client.post(
        reverse("admin:users_player_changelist"),
        {"action": "action_block_accounts", "_selected_action": str(boss.pk)},
        secure=True,
    )

    boss.user.refresh_from_db()
    assert boss.user.is_active is True


@pytest.mark.parametrize(
    ("permission", "is_active"), [("view_player", True), ("change_player", False)]
)
def test_bulk_block_requires_change_permission(
    client: Client, permission: str, is_active: bool
) -> None:
    """Блокировать игроков может только сотрудник с правом изменения."""
    player = Player.objects.create(
        user=User.objects.create_user(email="regular@example.test")
    )
    client.force_login(_staff("view_player", permission))

    client.post(
        reverse("admin:users_player_changelist"),
        {"action": "action_block_accounts", "_selected_action": str(player.pk)},
        secure=True,
    )

    player.user.refresh_from_db()
    assert player.user.is_active is is_active
