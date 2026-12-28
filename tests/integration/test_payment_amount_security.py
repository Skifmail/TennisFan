"""Сумму платежа определяет сервер, а подписка не выдаётся без оплаты."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.test import Client, override_settings
from django.urls import reverse

from apps.payments.models import PaymentRecord
from apps.subscriptions.models import (
    RegionalTierPrice,
    SubscriptionTier,
    UserSubscription,
)
from apps.users.models import Player, User
from tests.support.factories import make_player

pytestmark = pytest.mark.django_db

HUGE_AMOUNT = "1e1000000"


def _tier(**kwargs: object) -> SubscriptionTier:
    """Создать платный тариф."""
    defaults: dict[str, object] = {"name": "audit-tier", "price": Decimal("990.00")}
    return SubscriptionTier.objects.create(**{**defaults, **kwargs})


def _buyer(city: str = "Москва", has_paid: bool = True) -> Player:
    """Создать покупателя с заданным городом и историей оплат."""
    player = make_player(email_suffix="audit-buyer")
    Player.objects.filter(pk=player.pk).update(
        city=city, has_ever_paid_subscription=has_paid, birth_date=date(1990, 5, 1)
    )
    User.objects.filter(pk=player.user_id).update(
        first_name="Анна", last_name="Белова", phone="+79990001122"
    )
    player = Player.objects.select_related("user").get(pk=player.pk)
    return player


def _process(client: Client, **data: str) -> MagicMock:
    """Отправить форму оплаты и вернуть мок создания платежа в YooKassa."""
    with (
        patch(
            "apps.payments.views.create_payment",
            return_value=("audit-payment", "https://yookassa.test/pay"),
        ) as create,
        override_settings(YOOKASSA_SHOP_ID="shop", YOOKASSA_SECRET_KEY="test-key"),
    ):
        client.post(
            reverse("payment_process"), {"offer_accepted": "1", **data}, secure=True
        )
    return create


def test_subscription_price_ignores_amount_from_browser(client: Client) -> None:
    """Подменённая сумма не меняет цену тарифа."""
    tier = _tier()
    client.force_login(_buyer().user)

    create = _process(client, type="subscription", id=str(tier.pk), amount="1.00")

    assert create.call_args.kwargs["amount"] == "990.00"
    record = PaymentRecord.objects.get(yookassa_payment_id="audit-payment")
    assert record.amount == Decimal("990.00")


def test_subscription_uses_regional_price(client: Client) -> None:
    """Для региона сервер берёт региональную цену."""
    tier = _tier()
    RegionalTierPrice.objects.create(tier=tier, price=Decimal("590.00"))
    client.force_login(_buyer(city="Казань").user)

    create = _process(client, type="subscription", id=str(tier.pk), amount="1.00")

    assert create.call_args.kwargs["amount"] == "590.00"


@pytest.mark.parametrize(("has_paid", "expected"), [(False, "1.00"), (True, "990.00")])
def test_one_ruble_offer_only_for_first_purchase(
    client: Client, has_paid: bool, expected: str
) -> None:
    """Акция «первая за 1 ₽» действует только до первой оплаты."""
    tier = _tier(first_subscription_one_ruble=True)
    client.force_login(_buyer(has_paid=has_paid).user)

    create = _process(client, type="subscription", id=str(tier.pk), amount="5.00")

    assert create.call_args.kwargs["amount"] == expected


@pytest.mark.parametrize("tier_id", ["", "abc", "999999"])
def test_unknown_tier_creates_no_payment(client: Client, tier_id: str) -> None:
    """Без существующего тарифа платёж не создаётся."""
    client.force_login(_buyer().user)

    create = _process(client, type="subscription", id=tier_id, amount="1.00")

    create.assert_not_called()


def test_legacy_buy_link_leads_to_payment_and_grants_nothing(client: Client) -> None:
    """Старая ссылка ведёт на оплату и не выдаёт подписку."""
    tier = _tier()
    buyer = _buyer(has_paid=False)
    client.force_login(buyer.user)
    before = UserSubscription.objects.filter(user=buyer.user).values().first()

    response = client.get(reverse("buy_subscription", args=[tier.pk]), secure=True)

    assert response.status_code == 302
    assert response["Location"] == (
        f"{reverse('payment_preview')}?type=subscription&id={tier.pk}"
    )
    assert UserSubscription.objects.filter(user=buyer.user).values().first() == before
    assert not PaymentRecord.objects.filter(user=buyer.user).exists()
    buyer.refresh_from_db()
    assert buyer.has_ever_paid_subscription is False


@pytest.mark.parametrize("amount", [HUGE_AMOUNT, "NaN", "Infinity", "1000000.01", "-5"])
def test_donation_preview_rejects_unsafe_amount(client: Client, amount: str) -> None:
    """Огромная или нечисловая сумма отклоняется до форматирования."""
    response = client.get(
        reverse("payment_preview"), {"type": "donation", "amount": amount}, secure=True
    )

    assert response.status_code == 302
    assert response["Location"] == reverse("donate")


@pytest.mark.parametrize("amount", [HUGE_AMOUNT, "NaN", "Infinity"])
def test_donation_process_rejects_unsafe_amount(client: Client, amount: str) -> None:
    """Небезопасная сумма доната не доходит до платёжного шлюза."""
    create = _process(client, type="donation", amount=amount)

    create.assert_not_called()


def test_normal_donation_still_works(client: Client) -> None:
    """Обычный донат с запятой в сумме создаётся как раньше."""
    create = _process(client, type="donation", amount="150,50")

    assert create.call_args.kwargs["amount"] == "150.50"
