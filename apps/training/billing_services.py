"""Сервисы управления тарифами, подписками и квотами тренеров.

По умолчанию ``CoachBillingSettings.tariffs_enabled=False``: кабинеты тренеров
и публикация тренировок работают полностью бесплатно без ограничений.
При включении тарифов администратором сервис проверяет активную подписку,
льготный доступ и лимиты на количество опубликованных тренировок.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import cast

from django.utils import timezone
from loguru import logger

from .models import (
    Coach,
    CoachBillingSettings,
    CoachSubscription,
    CoachSubscriptionStatus,
    CoachTariffPlan,
    Training,
)


@dataclass(frozen=True, slots=True)
class CoachAccessStatus:
    """Расчётный статус тарифного доступа тренера к публикации профиля и тренировок."""

    tariffs_enabled: bool
    active_subscription: CoachSubscription | None
    plan_label: str
    is_free_grant: bool
    is_unlimited_trainings: bool
    max_active_trainings: int
    active_trainings_count: int
    total_trainings_count: int
    can_activate_profile: bool
    profile_block_reason: str
    can_publish_training: bool
    training_block_reason: str
    expires_at: datetime | None
    notice_text: str
    contact_url: str


def get_active_coach_subscription(
    coach: Coach,
    *,
    now: datetime | None = None,
) -> CoachSubscription | None:
    """Найти действующую подписку тренера (приоритет у льготных и активных планов)."""
    check_time = now or timezone.now()
    candidates = (
        CoachSubscription.objects.filter(
            coach=coach,
            status__in=[
                CoachSubscriptionStatus.ACTIVE,
                CoachSubscriptionStatus.TRIAL,
            ],
        )
        .select_related("plan")
        .order_by("-is_free_grant", "-created_at")
    )
    for sub in candidates:
        if sub.is_currently_valid(check_time):
            return cast(CoachSubscription, sub)
    return None


def get_coach_access_status(
    coach: Coach,
    *,
    excluding_training_id: int | None = None,
    settings_obj: CoachBillingSettings | None = None,
) -> CoachAccessStatus:
    """Рассчитать права публикации профиля и тренировок для конкретного тренера."""
    settings = settings_obj or CoachBillingSettings.load()
    active_qs = Training.objects.filter(coach=coach, is_active=True)
    if excluding_training_id is not None:
        active_qs = active_qs.exclude(pk=excluding_training_id)
    active_count = active_qs.count()
    total_count = Training.objects.filter(coach=coach).count()
    sub = get_active_coach_subscription(coach)

    if not settings.tariffs_enabled:
        plan_label = (
            sub.plan.name
            if sub and sub.plan_id and sub.plan
            else (
                "Льготный доступ" if sub and sub.is_free_grant else "Бесплатный режим"
            )
        )
        return CoachAccessStatus(
            tariffs_enabled=False,
            active_subscription=sub,
            plan_label=plan_label,
            is_free_grant=bool(sub and sub.is_free_grant),
            is_unlimited_trainings=True,
            max_active_trainings=0,
            active_trainings_count=active_count,
            total_trainings_count=total_count,
            can_activate_profile=True,
            profile_block_reason="",
            can_publish_training=True,
            training_block_reason="",
            expires_at=sub.expires_at if sub else None,
            notice_text="",
            contact_url=settings.contact_url_for_tariff,
        )

    notice = (settings.billing_notice_text or "").strip()
    contact_url = (settings.contact_url_for_tariff or "").strip()

    if sub is not None:
        is_grant = bool(sub.is_free_grant)
        plan_label = (
            "Бесплатная льгота"
            if is_grant and not sub.plan_id
            else (
                f"{sub.plan.name} (льгота)"
                if is_grant and sub.plan
                else (sub.plan.name if sub.plan else "Индивидуальный доступ")
            )
        )
        allows_profile = (
            True
            if is_grant or sub.plan is None
            else bool(sub.plan.allows_profile_publication)
        )
        can_profile = (
            True if not settings.coach_cabinet_requires_tariff else allows_profile
        )
        profile_reason = (
            ""
            if can_profile
            else "Текущий тариф не включает публикацию профиля в разделе «Наши тренеры»."
        )

        raw_limit = sub.effective_max_active_trainings()
        is_unlimited = (not settings.training_publish_requires_tariff) or (
            raw_limit == 0
        )
        can_publish = is_unlimited or (active_count < raw_limit)
        training_reason = (
            ""
            if can_publish
            else (
                f"Достигнут лимит тарифа «{plan_label}»: активно {active_count} из {raw_limit} "
                "тренировок. Увеличьте тариф или снимите с публикации одну из тренировок."
            )
        )
        return CoachAccessStatus(
            tariffs_enabled=True,
            active_subscription=sub,
            plan_label=plan_label,
            is_free_grant=is_grant,
            is_unlimited_trainings=is_unlimited,
            max_active_trainings=raw_limit,
            active_trainings_count=active_count,
            total_trainings_count=total_count,
            can_activate_profile=can_profile,
            profile_block_reason=profile_reason,
            can_publish_training=can_publish,
            training_block_reason=training_reason,
            expires_at=sub.expires_at,
            notice_text=notice,
            contact_url=contact_url,
        )

    # Нет активной подписки при включённых тарифах.
    can_profile = not settings.coach_cabinet_requires_tariff
    profile_reason = (
        ""
        if can_profile
        else (
            notice
            or "Для публикации профиля тренера в каталоге необходим активный тариф."
        )
    )

    if not settings.training_publish_requires_tariff:
        is_unlimited = True
        free_limit = 0
        can_publish = True
        training_reason = ""
    else:
        is_unlimited = False
        free_limit = int(settings.free_active_trainings_limit)
        can_publish = active_count < free_limit
        if can_publish:
            training_reason = ""
        elif free_limit == 0:
            training_reason = (
                notice
                or "Для публикации тренировок в каталоге необходимо подключить тариф тренера."
            )
        else:
            training_reason = (
                f"Без активного тарифа доступно публикаций: {free_limit} "
                f"(сейчас активно: {active_count}). Подключите тариф для размещения новых тренировок."
            )

    return CoachAccessStatus(
        tariffs_enabled=True,
        active_subscription=None,
        plan_label="Без тарифа",
        is_free_grant=False,
        is_unlimited_trainings=is_unlimited,
        max_active_trainings=free_limit,
        active_trainings_count=active_count,
        total_trainings_count=total_count,
        can_activate_profile=can_profile,
        profile_block_reason=profile_reason,
        can_publish_training=can_publish,
        training_block_reason=training_reason,
        expires_at=None,
        notice_text=notice,
        contact_url=contact_url,
    )


def grant_trial_subscription_if_configured(coach: Coach) -> CoachSubscription | None:
    """Выдать пробную подписку новому одобренному тренеру, если это включено в настройках."""
    settings = CoachBillingSettings.load()
    if not settings.tariffs_enabled or settings.trial_days_for_new_coaches <= 0:
        return None
    if get_active_coach_subscription(coach) is not None:
        return None

    plan = (
        CoachTariffPlan.objects.filter(is_active=True)
        .order_by("-price_monthly", "sort_order")
        .first()
    )
    now = timezone.now()
    sub = CoachSubscription.objects.create(
        coach=coach,
        plan=plan,
        status=CoachSubscriptionStatus.TRIAL,
        price_paid=Decimal("0.00"),
        started_at=now,
        expires_at=now + timedelta(days=int(settings.trial_days_for_new_coaches)),
        admin_note=(
            f"Автоматический пробный период ({settings.trial_days_for_new_coaches} дн.) "
            "при одобрении заявки тренера."
        ),
    )
    logger.info(
        "Выдана пробная подписка {} тренеру {} на {} дней",
        sub.pk,
        coach.pk,
        settings.trial_days_for_new_coaches,
    )
    return cast(CoachSubscription, sub)
