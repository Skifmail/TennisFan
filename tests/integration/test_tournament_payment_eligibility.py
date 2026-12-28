"""Оплата взноса доступна только тем, кто может зарегистрироваться."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.payments.models import PaymentRecord
from apps.tournaments.models import Tournament, TournamentAllowedCategory
from apps.users.models import Player, SkillLevel, User
from tests.support.factories import make_player, make_tournament

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("deny_external_network")]


@pytest.fixture
def player() -> Player:
    """Создать мужчину-новичка с полным профилем и подтверждённым email."""
    player = make_player(email_suffix="pay-eligibility", email_verified=True)
    Player.objects.filter(pk=player.pk).update(
        gender="male",
        city="Москва",
        birth_date=date(1990, 5, 1),
        skill_level=SkillLevel.NOVICE,
        is_verified=True,
    )
    User.objects.filter(pk=player.user_id).update(
        first_name="Иван", last_name="Белов", phone="+79990001122"
    )
    return Player.objects.select_related("user").get(pk=player.pk)


def _tournament(gender: str = "male", category: str = SkillLevel.NOVICE) -> Tournament:
    """Создать платный одиночный турнир с одной категорией."""
    tournament = make_tournament(
        start_date=timezone.localdate() + timedelta(days=7),
        entry_fee=1500,
        gender=gender,
    )
    TournamentAllowedCategory.objects.create(tournament=tournament, category=category)
    return tournament


def _pay(client: Client, tournament: Tournament) -> MagicMock:
    """Отправить форму оплаты взноса."""
    with (
        patch(
            "apps.payments.views.create_payment",
            return_value=("entry-1", "https://yookassa.test/pay"),
        ) as create,
        patch("apps.users.onboarding.tennis_strength_set", return_value=True),
        override_settings(YOOKASSA_SHOP_ID="shop", YOOKASSA_SECRET_KEY="test-key"),
    ):
        client.post(
            reverse("payment_process"),
            {"offer_accepted": "1", "type": "tournament", "id": str(tournament.pk)},
            secure=True,
        )
    return create


def test_eligible_player_can_pay(client: Client, player: Player) -> None:
    """Подходящий игрок оплачивает взнос как раньше."""
    client.force_login(player.user)

    create = _pay(client, _tournament())

    assert create.call_args.kwargs["amount"] == "1500.00"


@pytest.mark.parametrize("reason", ["gender", "category", "email"])
def test_ineligible_player_cannot_pay(
    client: Client, player: Player, reason: str
) -> None:
    """Без допуска платёж не создаётся."""
    tournament = _tournament(
        gender="female" if reason == "gender" else "male",
        category=(
            SkillLevel.PROFESSIONAL if reason == "category" else SkillLevel.NOVICE
        ),
    )
    if reason == "email":
        User.objects.filter(pk=player.user_id).update(email_verified=False)
    client.force_login(User.objects.get(pk=player.user_id))

    create = _pay(client, tournament)

    create.assert_not_called()
    assert not PaymentRecord.objects.filter(user=player.user).exists()


def test_registered_player_can_still_pay(client: Client, player: Player) -> None:
    """Уже допущенного участника смена категории не лишает оплаты."""
    tournament = _tournament(category=SkillLevel.PROFESSIONAL)
    tournament.participants.add(player)
    client.force_login(player.user)

    _pay(client, tournament).assert_called_once()
