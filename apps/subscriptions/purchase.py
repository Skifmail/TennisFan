"""Выдача оплаченной подписки: пересчёт остатка и защита акции «первая за 1 ₽»."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, cast

from django.db import transaction
from django.utils import timezone
from loguru import logger

from apps.users.models import Player

from .models import SubscriptionTier, UserSubscription
from .utils import get_tier_price_for_city, normalize_city_for_pricing

if TYPE_CHECKING:
    from apps.payments.models import PaymentRecord

FIRST_OFFER_KEY = "first_offer"
REFUND_REQUIRED_KEY = "refund_required"
FIRST_OFFER_ALREADY_USED = "first_offer_already_used"


def get_carried_time(
    subscription: UserSubscription, tier: SubscriptionTier, city: str, now: datetime
) -> timedelta:
    """Рассчитать, сколько оплаченного времени перейдёт в покупаемый тариф.

    При продлении того же тарифа остаток сохраняется целиком. При переходе на
    более дорогой он пересчитывается по стоимости дня. При переходе на более
    дешёвый остаток не растёт: иначе подписка за 1 ₽ превращалась бы в месяцы.

    Args:
        subscription (UserSubscription): Текущая подписка.
        tier (SubscriptionTier): Покупаемый тариф.
        city (str): Город покупателя.
        now (datetime): Момент расчёта.

    Returns:
        timedelta: Переносимое время, не больше фактического остатка.
    """
    if subscription.end_date is None or subscription.end_date <= now:
        return timedelta()
    remaining = cast(timedelta, subscription.end_date - now)
    if subscription.tier_id == tier.pk:
        return remaining
    old_price = get_tier_price_for_city(subscription.tier, subscription.purchase_city)
    # Умножаем накрест, чтобы не делить на нулевую цену.
    old_value = old_price * tier.duration_days
    new_value = get_tier_price_for_city(tier, city) * subscription.tier.duration_days
    if old_value >= new_value:
        return remaining
    return remaining * float(old_value / new_value)


@transaction.atomic
def activate_paid_subscription(record: PaymentRecord) -> UserSubscription | None:
    """Выдать подписку по подтверждённому платежу.

    Args:
        record (PaymentRecord): Успешный платёж за подписку.

    Returns:
        UserSubscription | None: Подписка либо ``None``, если тариф не найден или
        акция «первая за 1 ₽» уже использована и платёж нужно вернуть.
    """
    tier = (
        SubscriptionTier.objects.filter(pk=int(record.item_id)).first()
        if record.item_id.isdecimal()
        else None
    )
    if tier is None:
        logger.error("Тариф платежа {} не найден", record.pk)
        return None

    # Блокировка игрока выстраивает в очередь параллельные покупки по акции.
    player = Player.objects.select_for_update().filter(user_id=record.user_id).first()
    metadata = record.metadata or {}
    if (
        metadata.get(FIRST_OFFER_KEY)
        and player is not None
        and player.has_ever_paid_subscription
    ):
        record.metadata = {**metadata, REFUND_REQUIRED_KEY: FIRST_OFFER_ALREADY_USED}
        record.save(update_fields=["metadata"])
        logger.warning(
            "Платёж {} требует возврата: акция «первая за 1 ₽» уже использована",
            record.pk,
        )
        return None

    now = timezone.now()
    city = (player.city if player is not None else "") or ""
    UserSubscription.objects.get_or_create(
        user_id=record.user_id, defaults={"tier": tier, "end_date": now}
    )
    subscription = cast(
        UserSubscription,
        UserSubscription.objects.select_for_update().get(user_id=record.user_id),
    )
    carried_time = get_carried_time(subscription, tier, city, now)
    subscription.tier = tier
    subscription.is_active = True
    subscription.cancelled_at = None
    subscription.end_date = tier.apply_duration(now + carried_time)
    subscription.purchase_city = normalize_city_for_pricing(city)
    subscription.save()
    if not tier.is_unlimited and tier.fancoin_per_purchase > 0:
        subscription.add_fancoin(tier.fancoin_per_purchase)

    from .views import _mark_user_paid_subscription

    _mark_user_paid_subscription(record.user)
    return subscription
