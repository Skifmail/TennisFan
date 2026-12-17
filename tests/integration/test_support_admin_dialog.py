"""Страница диалога поддержки: автор сообщения и переход в профиль игрока."""

import pytest
from django.urls import reverse

from apps.core.models import SupportMessage
from apps.core.support_service import (
    SupportAuthor,
    create_admin_reply,
    create_user_message,
)
from tests.support.factories import make_player, make_user

pytestmark = pytest.mark.django_db


def _registered_author(user_id: int) -> SupportAuthor:
    return SupportAuthor(
        user_id=user_id,
        guest_email="",
        guest_name="",
        guest_session_key="",
    )


def _staff_client(client):
    admin = make_user(
        email="support-dialog-admin@test.local",
        is_staff=True,
        is_superuser=True,
    )
    client.force_login(admin)
    return client


def test_registered_user_dialog_links_to_player_profile(client):
    player = make_player(
        email_suffix="anna-dialog",
        first_name="Анна",
        last_name="Иванова",
    )
    message = create_user_message(
        author=_registered_author(player.user_id),
        text="Напишите мне в Ватсапп пожалуйста",
    )
    create_admin_reply(thread=message.thread, text="Добрый день, уточняю детали.")

    response = _staff_client(client).get(
        reverse("support_admin_thread", args=[message.thread_id]),
        secure=True,
    )

    assert response.status_code == 200
    html = response.content.decode()
    profile_url = reverse("profile", args=[player.pk])
    assert f'href="{profile_url}"' in html
    assert html.count(profile_url) >= 2
    assert "Анна Иванова" in html
    assert player.user.email in html
    assert "Администратор" in html
    assert "Зарегистрированный пользователь" in html


def test_registered_user_without_player_shows_identity_and_admin_link(client):
    user = make_user(
        email="no-player-dialog@test.local",
        first_name="Пётр",
        last_name="Смирнов",
    )
    message = create_user_message(
        author=_registered_author(user.pk),
        text="Вопрос без профиля игрока",
    )

    response = _staff_client(client).get(
        reverse("support_admin_thread", args=[message.thread_id]),
        secure=True,
    )

    assert response.status_code == 200
    html = response.content.decode()
    assert "Пётр Смирнов" in html
    assert user.email in html
    assert reverse("admin:users_user_change", args=[user.pk]) in html
    assert 'class="support-dialog-author-link"' not in html


def test_legacy_user_message_without_author_uses_thread_user(client):
    player = make_player(
        email_suffix="legacy-dialog",
        first_name="Ольга",
        last_name="Петрова",
    )
    message = create_user_message(
        author=_registered_author(player.user_id),
        text="Первое сообщение",
    )
    SupportMessage.objects.create(
        thread=message.thread,
        user=None,
        guest_name="",
        guest_contact="",
        text="Старое сообщение без автора",
    )

    response = _staff_client(client).get(
        reverse("support_admin_thread", args=[message.thread_id]),
        secure=True,
    )

    assert response.status_code == 200
    html = response.content.decode()
    profile_url = reverse("profile", args=[player.pk])
    assert html.count(profile_url) >= 3


def test_guest_dialog_shows_guest_identity_without_profile_link(client):
    message = create_user_message(
        author=SupportAuthor(
            user_id=None,
            guest_email="guest-dialog@test.local",
            guest_name="Мария Гость",
            guest_session_key="guest-dialog-session",
        ),
        text="Помогите с записью",
    )

    response = _staff_client(client).get(
        reverse("support_admin_thread", args=[message.thread_id]),
        secure=True,
    )

    assert response.status_code == 200
    html = response.content.decode()
    assert "Мария Гость" in html
    assert "guest-dialog@test.local" in html
    assert "Гость" in html
    assert "Зарегистрированный пользователь" not in html
    assert 'class="support-dialog-author-link"' not in html
    assert "Профиль игрока" not in html
