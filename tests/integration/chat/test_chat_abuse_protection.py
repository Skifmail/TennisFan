"""Защита чата: рассылка всем, раскрытие анонимов и возврат снятых ролей."""

import json
import re
from uuid import uuid4

import pytest
from django.test import Client
from django.urls import reverse
from pytest_mock import MockerFixture

from apps.chat import invitations, services
from apps.chat.consent import (
    accept_chat_consent,
    build_consent_form,
    withdraw_chat_consent,
)
from apps.chat.domain import ChatAccessError
from apps.chat.models import (
    ChatInvitation,
    ChatInvitationCampaign,
    ChatMembership,
    ChatRoom,
)
from apps.core.models import City
from apps.users.models import User
from tests.support.chat_legal import join_city_with_consent
from tests.support.factories import make_user

pytestmark = pytest.mark.django_db


def _accept(user: User, city: City, *, show_name: bool = False) -> ChatMembership:
    """Подтверждает настоящую форму согласий, создавая чат при его отсутствии."""
    form = build_consent_form(user=user, city=city)
    data = {
        "token": str(form["token"].value()),
        "personal_data": "on",
        "rules": "on",
    }
    if show_name:
        data |= {"disclosure": "on", "show_name": "on"}
    return accept_chat_consent(
        user=user, city=city, data=data, ip_address=None, user_agent="test"
    )


def _staff(email: str = "abuse-staff@test.local") -> User:
    """Создаёт владельца платформы."""
    return make_user(email=email, is_staff=True, is_superuser=True)


# ——— Рассылка всем пользователям ———


def test_platform_invitation_when_player_opened_city_chat_should_be_denied(
    client: Client,
) -> None:
    """Создатель чата города не рассылает приглашения всей платформе."""
    owner = make_user(email="abuse-owner@test.local")
    make_user(email="abuse-victim@test.local")
    member = _accept(owner, City.objects.create(name="Свободный город"))
    member.room.refresh_from_db()
    assert member.room.administrator_id == owner.pk

    with pytest.raises(ChatAccessError):
        invitations.preview_invitation(
            user=owner, room_id=member.room_id, audience="platform"
        )
    client.force_login(owner)
    url = reverse("chat:invitations", args=[member.room_id])
    assert 'value="platform"' not in client.get(url).content.decode()
    response = client.post(url, {"operation": "preview", "audience": "platform"})
    assert "preview" not in response.context
    assert not ChatInvitationCampaign.objects.exists()


def test_platform_invitation_when_staff_participates_should_stay_available(
    client: Client,
) -> None:
    """Уполномоченный сотрудник по-прежнему приглашает всех."""
    staff = _staff()
    make_user(email="abuse-recipient@test.local")
    member = _accept(staff, City.objects.create(name="Город сотрудника"))
    client.force_login(staff)
    url = reverse("chat:invitations", args=[member.room_id])
    assert 'value="platform"' in client.get(url).content.decode()
    response = client.post(url, {"operation": "preview", "audience": "platform"})
    assert response.context["preview"].count == 1


def test_platform_campaign_when_already_queued_by_player_should_be_cancelled(
    mocker: MockerFixture,
) -> None:
    """Рассылка, поставленная игроком до исправления, не доставляется."""
    send = mocker.patch(
        "apps.chat.invitations.send_invitation_email", return_value=True
    )
    owner = make_user(email="abuse-queued@test.local")
    victim = make_user(email="abuse-queued-victim@test.local")
    member = _accept(owner, City.objects.create(name="Город старой очереди"))
    campaign = ChatInvitationCampaign.objects.create(
        id=uuid4(),
        room_id=member.room_id,
        sender=owner,
        audience="platform",
        upper_user_id=victim.pk,
        estimated_count=1,
    )
    invitations.process_invitation_queue()
    campaign.refresh_from_db()
    assert campaign.status == "cancelled"
    assert not ChatInvitation.objects.exists()
    send.assert_not_called()


# ——— Скрытое имя ———


def test_anonymous_when_chatting_in_two_rooms_should_not_expose_shared_or_real_id(
    client: Client,
) -> None:
    """Обозначение отличается в каждой комнате и не совпадает с номером аккаунта."""
    hidden = make_user(email="anon-hidden@test.local", first_name="Тайна")
    reader = make_user(email="anon-reader@test.local")
    payloads = []
    for index, name in enumerate(("Первый город", "Второй город")):
        room = join_city_with_consent(
            user=reader, city_id=City.objects.create(name=name).pk
        )
        assert room.city is not None
        _accept(hidden, room.city, show_name=bool(index))
        ChatMembership.objects.filter(room=room, user=hidden).update(is_moderator=True)
        from apps.chat.models import ChatMessage

        ChatMessage.objects.create(
            room=room, author=hidden, text="Привет", client_id=uuid4()
        )
        client.force_login(reader)
        history = client.get(reverse("chat:history", args=[room.pk])).json()
        sync = client.get(reverse("chat:sync", args=[room.pk])).json()
        message = history["messages"][0]
        assert message["author_id"] != hidden.pk
        assert sync["moderator_ids"] == [message["author_id"]]
        assert message["conditions_url"].endswith(
            f"#participant-{message['author_id']}"
        )
        conditions = client.get(reverse("chat:data_conditions", args=[room.pk]))
        html = conditions.content.decode()
        assert f'id="participant-{message["author_id"]}"' in html
        assert f'id="participant-{hidden.pk}"' not in html
        assert f"Участник #{hidden.pk}<" not in html
        payloads.append(message)
    anonymous, named = payloads
    assert re.fullmatch(r"Участник #\d{6}", anonymous["author"])
    assert named["author"] == "Тайна"
    assert anonymous["author_id"] != named["author_id"]


def test_own_messages_when_room_opened_should_match_config_identifier(
    client: Client,
) -> None:
    """Браузер по-прежнему узнаёт свои сообщения."""
    user = make_user(email="anon-own@test.local")
    room = join_city_with_consent(
        user=user, city_id=City.objects.create(name="Город своих сообщений").pk
    )
    services.send_message(user=user, room_id=room.pk, text="Моё", client_id=uuid4())
    client.force_login(user)
    html = client.get(reverse("chat:room", args=[room.pk])).content.decode()
    match = re.search(r'id="chat-config"[^>]*>(.*?)</script>', html, re.S)
    assert match is not None
    config = json.loads(match.group(1))
    history = client.get(reverse("chat:history", args=[room.pk])).json()
    assert config["userId"] == history["messages"][0]["author_id"] != user.pk


def test_ban_when_public_identifier_sent_should_restrict_that_member(
    client: Client,
) -> None:
    """Модератор ограничивает участника, не зная номера его аккаунта."""
    owner = make_user(email="anon-ban-owner@test.local")
    target = make_user(email="anon-ban-target@test.local")
    member = _accept(owner, City.objects.create(name="Город ограничения"))
    assert member.room.city is not None
    target_member = _accept(target, member.room.city)
    client.force_login(owner)
    url = reverse("chat:action", args=[member.room_id])

    def ban(user_id: int) -> int:
        return client.post(
            url,
            {"action": "ban", "user_id": user_id, "banned": True},
            content_type="application/json",
        ).status_code

    assert ban(target.pk) == 404
    target_member.refresh_from_db()
    assert target_member.banned_until is None
    assert ban(target_member.public_id) == 200
    target_member.refresh_from_db()
    assert target_member.banned_until is not None


def test_management_when_name_hidden_should_not_show_account_number(
    client: Client,
) -> None:
    """Администратор чата видит обозначение и управляет ролью по нему."""
    owner = make_user(email="anon-role-owner@test.local")
    target = make_user(email="anon-role-target@test.local")
    member = _accept(owner, City.objects.create(name="Город ролей анонима"))
    assert member.room.city is not None
    target_member = _accept(target, member.room.city)
    client.force_login(owner)
    url = reverse("chat:management", args=[member.room_id])
    html = client.get(url).content.decode()
    assert target_member.public_label in html
    assert f'name="target_id" value="{target.pk}"' not in html
    response = client.post(
        url,
        {
            "operation": "moderator",
            "target_id": target_member.public_id,
            "enabled": "1",
        },
    )
    assert response.status_code == 302
    target_member.refresh_from_db()
    assert target_member.is_moderator


def test_invitation_when_account_number_guessed_should_not_reveal_name(
    client: Client,
) -> None:
    """Имя по перебираемому номеру не выдаётся: нужен результат поиска."""
    owner = make_user(email="anon-lookup-owner@test.local")
    target = make_user(email="anon-lookup@test.local", first_name="Засекречена")
    member = _accept(owner, City.objects.create(name="Город перебора"))
    client.force_login(owner)
    url = reverse("chat:invitations", args=[member.room_id])
    for guess in (str(target.pk), "подделка"):
        response = client.post(
            url, {"operation": "preview", "audience": "person", "target": guess}
        )
        assert "Засекречена" not in response.content.decode()
        assert "preview" not in response.context
    found = client.get(url, {"q": "Засекречена"}).context["candidates"]
    response = client.post(
        url, {"operation": "preview", "audience": "person", "target": found[0].token}
    )
    assert response.context["preview"].count == 1


# ——— Снятые роли ———


@pytest.mark.parametrize("method", ["delete", "deactivate"])
@pytest.mark.parametrize("role", ["administrator", "moderator"])
def test_role_when_staff_removes_member_should_not_return_after_rejoin(
    client: Client, method: str, role: str
) -> None:
    """Удалённый сотрудником управляющий возвращается обычным участником."""
    city = City.objects.create(name="Город снятия роли")
    owner = make_user(email="role-removed-owner@test.local")
    member = _accept(owner, city)
    removed = member
    if role == "moderator":
        removed = _accept(make_user(email="role-removed-mod@test.local"), city)
        ChatMembership.objects.filter(pk=removed.pk).update(is_moderator=True)
    client.force_login(_staff())
    room_query = f"?room_id={member.room_id}"
    if method == "delete":
        url = reverse("admin:chat_chatmembership_delete", args=[removed.pk])
        response = client.post(url + room_query, {"post": "yes"})
    else:
        url = reverse("admin:chat_chatmembership_change", args=[removed.pk])
        data = {"notifications_enabled": "on"}
        if role == "moderator":
            data["is_moderator"] = "on"
        response = client.post(url + room_query, data)
    assert response.status_code == 302

    room = ChatRoom.objects.get(pk=member.room_id)
    if role == "administrator":
        assert room.administrator_id is None
        assert room.management_events.filter(action="released", target=owner).exists()
    returned = _accept(removed.user, city)
    room.refresh_from_db()
    assert returned.is_active
    assert not returned.is_moderator
    assert room.administrator_id != removed.user_id or role == "moderator"
    sync = services.sync_events(user=removed.user, room_id=room.pk, after_id=0)
    assert not sync["can_moderate"]
    assert not sync["can_manage"]


@pytest.mark.parametrize("exit_kind", ["leave", "withdraw", "legacy"])
def test_moderator_when_left_and_rejoined_should_be_regular_member(
    exit_kind: str,
) -> None:
    """Роль не переживает выход, отзыв согласий и выходы до исправления."""
    city = City.objects.create(name="Город ушедшего модератора")
    _accept(make_user(email="role-left-owner@test.local"), city)
    moderator = make_user(email="role-left-mod@test.local")
    member = _accept(moderator, city)
    ChatMembership.objects.filter(pk=member.pk).update(is_moderator=True)
    if exit_kind == "leave":
        services.leave_room(user=moderator, room_id=member.room_id)
    elif exit_kind == "withdraw":
        withdraw_chat_consent(
            user=moderator, room_id=member.room_id, ip_address=None, user_agent="test"
        )
    else:
        ChatMembership.objects.filter(pk=member.pk).update(is_active=False)
    returned = _accept(moderator, city)
    assert returned.is_active
    assert not returned.is_moderator


def test_moderator_when_consent_updated_without_leaving_should_keep_role() -> None:
    """Повторное подтверждение настроек действующим модератором роль не снимает."""
    city = City.objects.create(name="Город обновления согласий")
    _accept(make_user(email="role-keep-owner@test.local"), city)
    moderator = make_user(email="role-keep-mod@test.local")
    member = _accept(moderator, city)
    ChatMembership.objects.filter(pk=member.pk).update(is_moderator=True)
    assert _accept(moderator, city, show_name=True).is_moderator
