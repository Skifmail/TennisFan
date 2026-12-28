"""Один платёж выдаёт услугу один раз, а остаток тарифа не дорожает."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.http import HttpResponseBase
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.clubs.models import (
    ClubMember,
    ClubMemberPlan,
    ClubMembershipFee,
    ClubMemberStatus,
    ClubPlayerPlan,
)
from apps.payments import yookassa_client
from apps.payments.models import PaymentRecord
from apps.payments.views import finalize_successful_payment
from apps.subscriptions.models import SubscriptionTier, UserSubscription
from apps.users.models import Player, User
from tests.support.factories import make_club, make_payment_record, make_player

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("deny_external_network")]

STATUS_PATH = "apps.payments.yookassa_client.get_payment_status"


@pytest.fixture(autouse=True)
def _mute_notifications() -> Iterator[None]:
    """Отключить письма и Telegram."""
    with (
        patch("apps.core.telegram_notify.notify_subscription_purchase"),
        patch("apps.subscriptions.utils.send_subscription_purchase_email"),
        patch("apps.core.email_service.send_club_plan_receipt_email"),
    ):
        yield


@pytest.fixture
def buyer() -> Player:
    """Создать покупателя, который ещё не оплачивал подписку."""
    return make_player(email_suffix="single-fulfilment", email_verified=True)


def _tier(
    name: str = "single", price: str = "900", **kwargs: object
) -> SubscriptionTier:
    """Создать платный тариф на 30 дней."""
    defaults: dict[str, object] = {"duration_days": 30, "fancoin_per_purchase": 5}
    return SubscriptionTier.objects.create(
        name=name, price=Decimal(price), **{**defaults, **kwargs}
    )


def _pending(user: User, tier: SubscriptionTier, **kwargs: object) -> PaymentRecord:
    """Создать ожидающий платёж за подписку."""
    return make_payment_record(
        user, item_id=str(tier.pk), **{"status": "pending", **kwargs}
    )


def _webhook(payment_id: object) -> HttpResponseBase:
    """Отправить вебхук об успешной оплате."""
    return Client().post(
        reverse("payment_webhook"),
        json.dumps({"event": "payment.succeeded", "object": {"id": payment_id}}),
        content_type="application/json",
        secure=True,
    )


def _return(client: Client, record: PaymentRecord) -> HttpResponseBase:
    """Вернуться со страницы оплаты."""
    session = client.session
    session["yookassa_pending"] = {
        "payment_id": record.yookassa_payment_id,
        "payment_type": record.payment_type,
        "item_id": record.item_id,
        "next": "",
    }
    session.save()
    client.cookies[settings.SESSION_COOKIE_NAME] = str(session.session_key)
    return client.get(reverse("payment_return"), secure=True)


def _run_once(action: Callable[[], object]) -> Callable[..., str]:
    """Выполнить параллельный запрос, пока первый ждёт ответа шлюза."""
    calls: list[int] = []

    def status(*_args: object) -> str:
        calls.append(1)
        if len(calls) == 1:
            action()
        return "succeeded"

    return status


@pytest.mark.parametrize("outer", ["webhook", "return"])
def test_parallel_callbacks_grant_subscription_once(
    client: Client, buyer: Player, outer: str
) -> None:
    """Одновременные вебхук и возврат выдают один период и один пакет FT."""
    record = _pending(buyer.user, _tier())
    client.force_login(buyer.user)

    with patch(
        STATUS_PATH, side_effect=_run_once(lambda: _webhook(record.yookassa_payment_id))
    ):
        if outer == "webhook":
            _webhook(record.yookassa_payment_id)
        else:
            _return(client, record)

    subscription = UserSubscription.objects.get(user=buyer.user)
    assert subscription.fancoin_balance == 5
    assert subscription.end_date is not None
    assert subscription.end_date < timezone.now() + timedelta(days=31)


def test_failed_grant_keeps_payment_pending_for_retry(buyer: Player) -> None:
    """Сбой выдачи не теряет оплаченную подписку: повтор вебхука её выдаёт."""
    record = _pending(buyer.user, _tier())

    with patch(STATUS_PATH, return_value="succeeded"):
        with (
            patch.object(UserSubscription, "add_fancoin", side_effect=RuntimeError),
            pytest.raises(RuntimeError),
        ):
            _webhook(record.yookassa_payment_id)
        record.refresh_from_db()
        assert record.status == "pending"
        _webhook(record.yookassa_payment_id)

    record.refresh_from_db()
    assert record.status == "succeeded"
    assert UserSubscription.objects.get(user=buyer.user).fancoin_balance == 5


def test_add_fancoin_keeps_concurrent_spend(buyer: Player) -> None:
    """Начисление на устаревший объект не возвращает уже потраченные FT."""
    subscription = UserSubscription.objects.create(
        user=buyer.user, tier=_tier(), fancoin_balance=10
    )
    UserSubscription.objects.filter(pk=subscription.pk).update(fancoin_balance=3)

    subscription.add_fancoin(5)

    assert subscription.fancoin_balance == 8
    assert UserSubscription.objects.get(pk=subscription.pk).fancoin_balance == 8


@pytest.mark.parametrize(
    ("old_price", "new_price", "expected_days"),
    [("300", "900", 50), ("900", "300", 90), ("900", "900", 90), ("0", "900", 30)],
)
def test_remaining_time_is_converted_by_price(
    buyer: Player, old_price: str, new_price: str, expected_days: int
) -> None:
    """60 дней дешёвого тарифа дают 20 дней втрое более дорогого."""
    old, new = _tier("old", old_price), _tier("new", new_price)
    UserSubscription.objects.create(
        user=buyer.user, tier=old, end_date=timezone.now() + timedelta(days=60)
    )

    finalize_successful_payment(_pending(buyer.user, new, status="succeeded"))

    subscription = UserSubscription.objects.get(user=buyer.user)
    assert subscription.tier == new
    assert subscription.end_date is not None
    expected = timezone.now() + timedelta(days=expected_days)
    assert abs(subscription.end_date - expected) < timedelta(minutes=5)


def test_preview_shows_converted_time_before_payment(
    client: Client, buyer: Player
) -> None:
    """До оплаты видно, сколько дней прежнего тарифа перейдёт в новый."""
    old, new = _tier("old", "300"), _tier("new", "900")
    UserSubscription.objects.create(
        user=buyer.user, tier=old, end_date=timezone.now() + timedelta(days=60)
    )
    client.force_login(buyer.user)
    url = reverse("payment_preview")

    change = client.get(url, {"type": "subscription", "id": new.pk}, secure=True)
    renewal = client.get(url, {"type": "subscription", "id": old.pk}, secure=True)

    assert "60 дн. → 20 дн. нового тарифа" in change.content.decode()
    assert "нового тарифа" not in renewal.content.decode()


def test_first_offer_is_granted_only_once(client: Client, buyer: Player) -> None:
    """Из двух заранее созданных платежей по 1 ₽ подписку даёт только первый."""
    tier = _tier(first_subscription_one_ruble=True)
    Player.objects.filter(pk=buyer.pk).update(birth_date="1990-05-01", city="Москва")
    User.objects.filter(pk=buyer.user_id).update(
        first_name="Анна", last_name="Белова", phone="+79990001122"
    )
    client.force_login(User.objects.get(pk=buyer.user_id))
    for payment_id in ("offer-1", "offer-2"):
        with (
            patch(
                "apps.payments.views.create_payment",
                return_value=(payment_id, "https://yookassa.test/pay"),
            ) as create,
            override_settings(YOOKASSA_SHOP_ID="shop", YOOKASSA_SECRET_KEY="test-key"),
        ):
            client.post(
                reverse("payment_process"),
                {"offer_accepted": "1", "type": "subscription", "id": str(tier.pk)},
                secure=True,
            )
        assert create.call_args.kwargs["amount"] == "1.00"

    second = PaymentRecord.objects.get(yookassa_payment_id="offer-2")
    with patch(STATUS_PATH, return_value="succeeded"):
        _webhook("offer-1")
        after_first = UserSubscription.objects.filter(user=buyer.user).values().get()
        response = _return(client, second)

    assert (
        UserSubscription.objects.filter(user=buyer.user).values().get() == after_first
    )
    second.refresh_from_db()
    assert second.status == "succeeded"
    assert second.metadata["refund_required"] == "first_offer_already_used"
    assert response["Location"] == reverse("pricing")


@pytest.mark.parametrize(
    "payment_id", ["paid-1#1", "paid-1?x=1", "../refunds", "paid-1/", "", " paid-1", {}]
)
def test_client_rejects_malformed_payment_id(payment_id: object) -> None:
    """Псевдоним платежа не доходит до API YooKassa."""
    with patch.object(yookassa_client.requests, "get") as get:
        details = yookassa_client.get_payment_details_with_credentials(
            payment_id, "shop", "secret"  # type: ignore[arg-type]
        )

    assert details is None
    get.assert_not_called()


@pytest.mark.parametrize(("reply_id", "is_ok"), [("PAID-1", False), ("paid-1", True)])
def test_client_requires_same_id_in_reply(reply_id: str, is_ok: bool) -> None:
    """Ответ о другом платеже не считается подтверждением."""
    reply = MagicMock(status_code=200)
    reply.json.return_value = {"id": reply_id, "status": "succeeded"}
    with patch.object(yookassa_client.requests, "get", return_value=reply):
        status = yookassa_client.get_payment_status_with_credentials(
            "paid-1", "shop", "secret"
        )

    assert (status == "succeeded") is is_ok


@pytest.fixture
def club_payment(buyer: Player) -> dict[str, object]:
    """Создать клуб с тарифом и метаданные его оплаты."""
    club = make_club(name="Клуб", slug="single-club")
    ClubMember.objects.create(
        club=club, user=buyer.user, status=ClubMemberStatus.ACTIVE
    )
    ClubMembershipFee.objects.create(
        club=club,
        amount=Decimal("300"),
        payment_provider=ClubMembershipFee.PaymentProvider.YOOKASSA,
        payment_shop_id="shop",
        payment_api_key="key",
        is_active=True,
    )
    plan = ClubPlayerPlan.objects.create(
        club=club,
        name="Тариф",
        monthly_fee=Decimal("1200"),
        duration_days=30,
        max_tournaments_per_month=6,
        is_active=True,
    )
    return {
        "payment_type": "club_plan",
        "club_id": club.pk,
        "club_plan_id": plan.pk,
        "user_id": buyer.user_id,
    }


def _club_webhook(payment_id: str, metadata: dict[str, object]) -> None:
    """Отправить клубный вебхук; HTTP-ответ шлюза подменён."""
    reply = MagicMock(status_code=200)
    reply.json.return_value = {
        "id": "club-paid-1",
        "status": "succeeded",
        "metadata": metadata,
    }
    with (
        patch("apps.clubs.views.payments.decrypt_secret", return_value="key"),
        patch.object(yookassa_client.requests, "get", return_value=reply),
    ):
        response = Client().post(
            reverse("clubs:club_payment_webhook"),
            json.dumps(
                {
                    "event": "payment.succeeded",
                    "object": {
                        "id": payment_id,
                        "status": "succeeded",
                        "metadata": metadata,
                    },
                }
            ),
            content_type="application/json",
            secure=True,
        )
    assert response.status_code == 200


def test_club_webhook_alias_does_not_extend_plan(
    club_payment: dict[str, object],
) -> None:
    """Повтор оплаченного платежа с «#1» не продлевает клубный тариф."""
    _club_webhook("club-paid-1", club_payment)
    before = ClubMemberPlan.objects.values().get()

    _club_webhook("club-paid-1#1", club_payment)
    _club_webhook("club-paid-1", club_payment)

    assert ClubMemberPlan.objects.values().get() == before


def test_club_return_after_webhook_does_not_extend_plan(
    client: Client, buyer: Player, club_payment: dict[str, object]
) -> None:
    """Возврат на сайт после вебхука не выдаёт клубный тариф второй раз."""
    _club_webhook("club-paid-1", club_payment)
    before = ClubMemberPlan.objects.values(
        "ended_at", "bonus_tournaments_balance"
    ).get()
    client.force_login(buyer.user)
    session = client.session
    session["club_plan_payment_pending"] = {
        "payment_id": "club-paid-1",
        "plan_id": club_payment["club_plan_id"],
        "club_slug": "single-club",
        "amount": "1000.00",
        "balance_amount": "200.00",
        "total_amount": "1200.00",
    }
    session.save()
    client.cookies[settings.SESSION_COOKIE_NAME] = str(session.session_key)

    with (
        patch("apps.clubs.views.subscription.decrypt_secret", return_value="key"),
        patch(
            "apps.clubs.views.subscription.get_payment_status_with_credentials",
            return_value="succeeded",
        ),
    ):
        response = client.get(reverse("clubs:my_plan_payment_return"), secure=True)

    assert response.status_code == 302
    after = ClubMemberPlan.objects.values("ended_at", "bonus_tournaments_balance").get()
    assert after == before
    record = PaymentRecord.objects.get(yookassa_payment_id="club-paid-1")
    assert record.metadata["balance_amount"] == "200.00"
