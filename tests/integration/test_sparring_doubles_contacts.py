"""Контакты участников парного и командного спарринга после создания матча."""

import pytest
from django.test import Client
from django.urls import reverse

from apps.sparring.doubles_services import (
    accept_join_request,
    confirm_match,
    create_doubles_request,
    create_join_request,
)
from apps.sparring.models import (
    DoublesJoinRequestStatus,
    DoublesMatchRequest,
    TeamSide,
)
from apps.users.models import Player
from tests.support.factories import make_player

pytestmark = pytest.mark.django_db

AUTHOR_PHONE = "+7 (999) 000-00-01"
PARTNER_PHONE = "+7 (999) 000-00-02"
OPPONENT_PHONE = "+7 (999) 000-00-03"
OPPONENT2_PHONE = "+7 (999) 000-00-04"


def _make_team() -> tuple[Player, Player, Player, Player]:
    """Создать четыре профиля с телефонами и уникальными Telegram-никами."""
    author = make_player(email_suffix="contacts-author", phone=AUTHOR_PHONE)
    partner = make_player(email_suffix="contacts-partner", phone=PARTNER_PHONE)
    opponent = make_player(email_suffix="contacts-opponent", phone=OPPONENT_PHONE)
    opponent2 = make_player(email_suffix="contacts-opponent-2", phone=OPPONENT2_PHONE)
    for player, nickname in (
        (author, "author_unique"),
        (partner, "partner_unique"),
        (opponent, "opponent_unique"),
        (opponent2, "opponent_two_unique"),
    ):
        player.telegram = nickname
        player.save(update_fields=["telegram"])
    return author, partner, opponent, opponent2


def _confirmed_request(
    author: Player, partner: Player, opponent: Player, opponent2: Player
) -> DoublesMatchRequest:
    """Создать парную заявку и подтвердить матч обеими командами."""
    request = create_doubles_request(
        created_by=author,
        city="Москва",
        is_friendly=True,
        partner=partner,
    )
    create_join_request(
        match_request_id=request.pk,
        created_by=opponent,
        target_side=TeamSide.OPPONENT[0],
        players=[opponent, opponent2],
    )
    join = request.join_requests.get(status=DoublesJoinRequestStatus.PENDING)
    accept_join_request(
        match_request_id=request.pk,
        join_request_id=join.pk,
        accepted_by=author,
    )
    confirm_match(match_request_id=request.pk, confirmed_by=author)
    return request


def test_participant_sees_other_participants_contacts_after_match_created(
    client: Client,
) -> None:
    """После создания матча участник видит контакты остальных игроков, но не свои."""
    author, partner, opponent, opponent2 = _make_team()
    request = _confirmed_request(author, partner, opponent, opponent2)
    client.force_login(author.user)

    response = client.get(reverse("doubles_detail", args=[request.pk]), secure=True)

    html = response.content.decode()
    assert response.status_code == 200
    assert "Контакты участников" in html
    assert "partner_unique" in html
    assert "opponent_unique" in html
    assert "opponent_two_unique" in html
    assert "Позвонить" in html
    assert "author_unique" not in html


def test_outsider_does_not_see_contacts(client: Client) -> None:
    """Зритель со стороны не получает контакты участников созданного матча."""
    author, partner, opponent, opponent2 = _make_team()
    request = _confirmed_request(author, partner, opponent, opponent2)
    outsider = make_player(email_suffix="contacts-outsider")
    client.force_login(outsider.user)

    response = client.get(reverse("doubles_detail", args=[request.pk]), secure=True)

    html = response.content.decode()
    assert response.status_code == 200
    assert "Контакты участников" not in html
    assert "opponent_unique" not in html


def test_contacts_hidden_until_match_created(client: Client) -> None:
    """До подтверждения состава контакты на странице заявки не показываются."""
    author, partner, opponent, opponent2 = _make_team()
    request = create_doubles_request(
        created_by=author,
        city="Москва",
        is_friendly=True,
        partner=partner,
    )
    create_join_request(
        match_request_id=request.pk,
        created_by=opponent,
        target_side=TeamSide.OPPONENT[0],
        players=[opponent, opponent2],
    )
    join = request.join_requests.get(status=DoublesJoinRequestStatus.PENDING)
    accept_join_request(
        match_request_id=request.pk,
        join_request_id=join.pk,
        accepted_by=author,
    )
    client.force_login(author.user)

    response = client.get(reverse("doubles_detail", args=[request.pk]), secure=True)

    html = response.content.decode()
    assert response.status_code == 200
    assert "Контакты участников" not in html
    assert "opponent_unique" not in html
