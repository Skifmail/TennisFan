"""Сервисы единой базы клиентов, журнала занятий и сводки «CRM-тренировки»."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

from django.db import transaction
from django.db.models import Count, DecimalField, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone
from loguru import logger

from apps.core.contact_utils import normalize_russian_phone
from apps.courts.models import Court
from apps.users.models import Player, User

from .models import (
    Coach,
    CoachApplication,
    CoachApplicationStatus,
    CoachBillingSettings,
    CoachSubscription,
    CoachSubscriptionStatus,
    CoachTariffPlan,
    Training,
    TrainingCRMClient,
    TrainingCRMClientSource,
    TrainingCRMClientStatus,
    TrainingCRMContactActionType,
    TrainingCRMContactLog,
    TrainingCRMPaymentStatus,
    TrainingCRMSession,
    TrainingCRMSessionStatus,
    TrainingEnrollment,
    TrainingType,
)


def _cyrillic_case_variants(token: str) -> list[str]:
    """Сформировать варианты регистра токена для надёжного поиска по кириллице."""
    cleaned = token.strip()
    if not cleaned:
        return []
    variants = {
        cleaned,
        cleaned.lower(),
        cleaned.upper(),
        cleaned.capitalize(),
        cleaned.title(),
    }
    return [v for v in variants if v]


def _phone_search_variants(token: str) -> list[str]:
    """Вернуть цифровые варианты телефонного номера для поиска."""
    digits = "".join(ch for ch in token if ch.isdigit())
    if len(digits) < 4:
        return []
    variants = {digits}
    if len(digits) == 11 and digits[0] in {"7", "8"}:
        tail = digits[1:]
        variants.update({tail, f"7{tail}", f"8{tail}", f"+7{tail}"})
    elif len(digits) == 10:
        variants.update({f"7{digits}", f"8{digits}", f"+7{digits}"})
    return list(variants)


def _phone_digit_regex(digits: str) -> str:
    """Собрать регулярное выражение поиска цифр независимо от скобок, пробелов и дефисов."""
    return r"[\s\-\(\)]*".join(digits)


def build_client_search_query(search_term: str, *, prefix: str = "") -> Q:
    """Построить составной Q-фильтр по ФИО, контактам, городу и заметкам клиента.

    Args:
        search_term: Поисковая строка администратора.
        prefix: Префикс связи (например, ``"client__"`` для поиска из занятий).

    Returns:
        Q: Готовое условие фильтрации ORM.
    """
    tokens = [t for t in search_term.split() if t.strip()]
    if not tokens:
        return Q()

    combined = Q()
    for token in tokens:
        token_q = (
            Q(**{f"{prefix}email__icontains": token})
            | Q(**{f"{prefix}telegram__icontains": token.lstrip("@")})
            | Q(**{f"{prefix}max_contact__icontains": token})
        )
        for variant in _cyrillic_case_variants(token):
            token_q |= (
                Q(**{f"{prefix}full_name__contains": variant})
                | Q(**{f"{prefix}city__contains": variant})
                | Q(**{f"{prefix}notes__contains": variant})
                | Q(**{f"{prefix}source_details__contains": variant})
                | Q(**{f"{prefix}preferred_location_note__contains": variant})
            )
        for phone_var in _phone_search_variants(token):
            token_q |= Q(**{f"{prefix}phone__contains": phone_var}) | Q(
                **{f"{prefix}whatsapp__contains": phone_var}
            )
        raw_digits = "".join(ch for ch in token if ch.isdigit())
        if len(raw_digits) >= 4:
            tail_digits = (
                raw_digits[1:]
                if len(raw_digits) == 11 and raw_digits[0] in {"7", "8"}
                else raw_digits
            )
            rx = _phone_digit_regex(tail_digits)
            token_q |= Q(**{f"{prefix}phone__regex": rx}) | Q(
                **{f"{prefix}whatsapp__regex": rx}
            )
        combined &= token_q
    return combined


def _clean_telegram_handle(value: str) -> str:
    """Привести ник Telegram к нижнему регистру без ``@`` и префикса ``t.me/``."""
    raw = (value or "").strip()
    if not raw:
        return ""
    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        if raw.lower().startswith(prefix):
            raw = raw[len(prefix) :]
            break
    return raw.strip().strip("/").lstrip("@").lower()


def _find_matching_crm_client(
    enrollment: TrainingEnrollment,
) -> TrainingCRMClient | None:
    """Найти существующую карточку клиента CRM для заявки с сайта без дублей."""
    if enrollment.crm_client_id:
        existing = TrainingCRMClient.objects.filter(pk=enrollment.crm_client_id).first()
        if existing is not None:
            return cast(TrainingCRMClient, existing)

    if enrollment.player_id:
        by_player = TrainingCRMClient.objects.filter(
            player_id=enrollment.player_id
        ).first()
        if by_player is not None:
            return cast(TrainingCRMClient, by_player)

    norm_phone = normalize_russian_phone(enrollment.whatsapp)
    if norm_phone:
        tail = "".join(ch for ch in norm_phone if ch.isdigit())[-10:]
        if len(tail) == 10:
            by_phone = TrainingCRMClient.objects.filter(
                Q(phone__contains=tail) | Q(whatsapp__contains=tail)
            ).first()
            if by_phone is not None:
                return cast(TrainingCRMClient, by_phone)

    tg = _clean_telegram_handle(enrollment.telegram)
    if tg and len(tg) >= 3:
        for candidate in TrainingCRMClient.objects.exclude(telegram="")[:200]:
            if _clean_telegram_handle(candidate.telegram) == tg:
                return cast(TrainingCRMClient, candidate)

    email = (enrollment.email or "").strip().lower()
    if email:
        by_email = TrainingCRMClient.objects.filter(email__iexact=email).first()
        if by_email is not None:
            return cast(TrainingCRMClient, by_email)

    return None


@transaction.atomic
def sync_enrollment_to_crm_client(
    enrollment: TrainingEnrollment,
    *,
    actor: User | None = None,
) -> TrainingCRMClient:
    """Связать заявку с сайта с единой базой клиентов CRM (создав или обновив карточку)."""
    client = _find_matching_crm_client(enrollment)
    coach = enrollment.assigned_coach or enrollment.requested_coach
    if coach is None and enrollment.training_id:
        coach = enrollment.training.coach

    player = enrollment.player
    player_user = getattr(player, "user", None) if player is not None else None

    display_name = enrollment.get_display_name()
    phone_val = (enrollment.whatsapp or "").strip()
    if not phone_val and player_user is not None:
        phone_val = str(player_user.phone or "").strip()
    wa_val = (enrollment.whatsapp or "").strip()
    if not wa_val and player is not None:
        wa_val = str(player.whatsapp or "").strip()
    tg_val = (enrollment.telegram or "").strip()
    if not tg_val and player is not None:
        tg_val = str(player.telegram or "").strip()
    email_val = (enrollment.email or "").strip()
    if not email_val and player_user is not None:
        email_val = str(player_user.email or "").strip()
    city_val = ""
    if player is not None and player.city:
        city_val = str(player.city).strip()
    elif enrollment.training_id and enrollment.training.city:
        city_val = str(enrollment.training.city).strip()
    skill_val = str(player.skill_level or "") if player is not None else ""
    sport_val = (
        enrollment.training.sport
        if enrollment.training_id and enrollment.training.sport
        else "tennis"
    )

    mapped_status = TrainingCRMClientStatus.LEAD
    if enrollment.status == TrainingEnrollment.Status.CONFIRMED:
        mapped_status = TrainingCRMClientStatus.TRIAL
    elif enrollment.status == TrainingEnrollment.Status.COMPLETED:
        mapped_status = TrainingCRMClientStatus.ACTIVE

    if client is None:
        note_lines: list[str] = []
        if enrollment.training_id:
            note_lines.append(
                f"Заявка с сайта #{enrollment.pk}: {enrollment.training.title}"
            )
        if enrollment.message:
            note_lines.append(f"Пожелание клиента: {enrollment.message.strip()}")
        client = TrainingCRMClient.objects.create(
            full_name=display_name[:200],
            player=player,
            assigned_coach=coach,
            sport=sport_val,
            skill_level=skill_val,
            phone=phone_val[:30],
            whatsapp=wa_val[:30],
            telegram=tg_val[:100],
            max_contact=(str(player.max_contact or "")[:500] if player else ""),
            email=email_val,
            city=city_val[:100],
            preferred_court=enrollment.desired_court,
            source=TrainingCRMClientSource.SITE,
            source_details=(
                enrollment.training.title[:200] if enrollment.training_id else ""
            ),
            status=mapped_status,
            last_contacted_at=enrollment.contacted_at,
            notes="\n".join(note_lines),
            created_by=actor,
        )
        logger.info(
            "Создана карточка клиента CRM {} из заявки #{}",
            client.pk,
            enrollment.pk,
        )
    else:
        changed_fields: list[str] = []
        if player is not None and client.player_id is None:
            client.player = player
            changed_fields.append("player")
        if coach is not None and (
            client.assigned_coach_id is None or enrollment.assigned_coach_id is not None
        ):
            if client.assigned_coach_id != coach.pk:
                client.assigned_coach = coach
                changed_fields.append("assigned_coach")
        if phone_val and not client.phone:
            client.phone = phone_val[:30]
            changed_fields.append("phone")
        if wa_val and not client.whatsapp:
            client.whatsapp = wa_val[:30]
            changed_fields.append("whatsapp")
        if tg_val and not client.telegram:
            client.telegram = tg_val[:100]
            changed_fields.append("telegram")
        if email_val and not client.email:
            client.email = email_val
            changed_fields.append("email")
        if city_val and not client.city:
            client.city = city_val[:100]
            changed_fields.append("city")
        if skill_val and not client.skill_level:
            client.skill_level = skill_val
            changed_fields.append("skill_level")
        if enrollment.desired_court_id and client.preferred_court_id is None:
            client.preferred_court = enrollment.desired_court
            changed_fields.append("preferred_court")
        if changed_fields:
            changed_fields.append("updated_at")
            client.save(update_fields=changed_fields)

    if enrollment.crm_client_id != client.pk:
        enrollment.crm_client = client
        enrollment.save(update_fields=["crm_client", "updated_at"])

    return client


def sync_all_unlinked_enrollments(*, actor: User | None = None) -> int:
    """Синхронизировать все не привязанные заявки с сайта в единую базу клиентов."""
    unlinked = list(
        TrainingEnrollment.objects.filter(crm_client__isnull=True).select_related(
            "training__coach",
            "assigned_coach",
            "requested_coach",
            "player__user",
            "desired_court",
        )
    )
    synced = 0
    for item in unlinked:
        sync_enrollment_to_crm_client(item, actor=actor)
        synced += 1
    return synced


@transaction.atomic
def log_crm_client_contact(
    client: TrainingCRMClient,
    *,
    actor: User | None,
    action_type: str,
    note: str = "",
    status_after: str = "",
    next_contact_date: date | None = None,
    clear_next_contact: bool = False,
) -> TrainingCRMContactLog:
    """Зафиксировать звонок, сообщение или заметку в истории клиента CRM."""
    now = timezone.now()
    update_fields = ["updated_at"]

    if action_type in {
        TrainingCRMContactActionType.CALL,
        TrainingCRMContactActionType.MESSAGE,
    }:
        client.last_contacted_at = now
        update_fields.append("last_contacted_at")

    valid_statuses = {choice[0] for choice in TrainingCRMClientStatus.choices}
    applied_status = ""
    if status_after and status_after in valid_statuses:
        applied_status = status_after
        if client.status != status_after:
            client.status = status_after
            update_fields.append("status")

    if next_contact_date is not None:
        client.next_contact_date = next_contact_date
        update_fields.append("next_contact_date")
    elif clear_next_contact:
        client.next_contact_date = None
        update_fields.append("next_contact_date")

    client.save(update_fields=list(set(update_fields)))

    entry = TrainingCRMContactLog.objects.create(
        client=client,
        actor=actor,
        action_type=action_type,
        status_after=applied_status,
        next_contact_date=next_contact_date,
        note=(note or "").strip(),
    )
    return cast(TrainingCRMContactLog, entry)


@transaction.atomic
def create_quick_crm_session(
    client: TrainingCRMClient,
    *,
    actor: User | None,
    scheduled_at: datetime,
    duration_minutes: int = 60,
    training_type: str = "individual",
    coach: Coach | None = None,
    court: Court | None = None,
    location_text: str = "",
    price: Decimal = Decimal("0.00"),
    court_price: Decimal = Decimal("0.00"),
    payment_status: str = "unpaid",
    status: str = "scheduled",
    notes: str = "",
    training: Training | None = None,
    enrollment: TrainingEnrollment | None = None,
) -> TrainingCRMSession:
    """Быстро добавить тренировку клиенту и отразить её в хронологии CRM."""
    resolved_coach = coach or client.assigned_coach
    if resolved_coach is None and actor is not None:
        resolved_coach = Coach.objects.filter(user=actor).first()

    session = TrainingCRMSession.objects.create(
        client=client,
        coach=resolved_coach,
        training=training,
        enrollment=enrollment,
        sport=client.sport,
        training_type=training_type,
        scheduled_at=scheduled_at,
        duration_minutes=max(15, int(duration_minutes or 60)),
        court=court or client.preferred_court,
        location_text=(location_text or "").strip(),
        status=status,
        price=price,
        court_price=court_price,
        payment_status=payment_status,
        notes=(notes or "").strip(),
        created_by=actor,
    )

    client_updates = ["updated_at"]
    if resolved_coach is not None and client.assigned_coach_id is None:
        client.assigned_coach = resolved_coach
        client_updates.append("assigned_coach")
    if status == TrainingCRMSessionStatus.COMPLETED and client.status in {
        TrainingCRMClientStatus.LEAD,
        TrainingCRMClientStatus.TRIAL,
    }:
        client.status = TrainingCRMClientStatus.ACTIVE
        client_updates.append("status")
    elif client.status == TrainingCRMClientStatus.LEAD:
        client.status = TrainingCRMClientStatus.TRIAL
        client_updates.append("status")
    client.save(update_fields=list(set(client_updates)))

    local_dt = (
        timezone.localtime(scheduled_at)
        if timezone.is_aware(scheduled_at)
        else scheduled_at
    )
    type_label = str(
        dict(TrainingType.choices).get(session.training_type, session.training_type)
    )
    summary_note = f"Занятие {local_dt:%d.%m.%Y %H:%M} · {type_label}"
    if session.price and session.price > 0:
        summary_note += f" · {session.price:,.0f} ₽"
    if notes.strip():
        summary_note += f"\n{notes.strip()}"

    TrainingCRMContactLog.objects.create(
        client=client,
        actor=actor,
        action_type=TrainingCRMContactActionType.SESSION_BOOKED,
        status_after=client.status,
        note=summary_note,
    )
    return cast(TrainingCRMSession, session)


def player_defaults_for_crm_client(player: Player) -> dict[str, str]:
    """Вернуть словарь полей профиля игрока для автозаполнения формы клиента CRM."""
    user = getattr(player, "user", None)
    full_name = ""
    email = ""
    phone = ""
    if user is not None:
        full_name = (user.get_full_name() or user.get_display_name() or "").strip()
        email = str(user.email or "").strip()
        phone = str(user.phone or "").strip()
    return {
        "full_name": full_name,
        "phone": phone or str(player.whatsapp or "").strip(),
        "whatsapp": str(player.whatsapp or phone or "").strip(),
        "telegram": str(player.telegram or "").strip(),
        "max_contact": str(player.max_contact or "").strip(),
        "email": email,
        "city": str(player.city or "").strip(),
        "skill_level": str(player.skill_level or "").strip(),
    }


def build_training_crm_dashboard_context() -> dict[str, Any]:
    """Собрать операционную сводку для главного экрана «CRM-тренировки»."""
    now = timezone.now()
    today = timezone.localdate()
    week_ahead = now + timedelta(days=7)

    billing = CoachBillingSettings.load()

    pending_enrollments_qs = TrainingEnrollment.objects.filter(
        assigned_at__isnull=True
    ).select_related("training", "requested_coach", "player__user", "desired_court")
    pending_enrollments_count = pending_enrollments_qs.count()
    total_enrollments_count = TrainingEnrollment.objects.count()

    pending_coach_apps_qs = CoachApplication.objects.filter(
        status=CoachApplicationStatus.PENDING
    ).select_related("applicant_user")
    pending_coach_apps_count = pending_coach_apps_qs.count()

    clients_total = TrainingCRMClient.objects.count()
    clients_active = TrainingCRMClient.objects.filter(
        status__in=[TrainingCRMClientStatus.ACTIVE, TrainingCRMClientStatus.TRIAL]
    ).count()
    due_contacts_qs = (
        TrainingCRMClient.objects.filter(
            next_contact_date__isnull=False,
            next_contact_date__lte=today,
        )
        .exclude(status=TrainingCRMClientStatus.INACTIVE)
        .select_related("assigned_coach", "player__user")
        .order_by("next_contact_date", "-updated_at")
    )
    due_contacts_count = due_contacts_qs.count()

    today_sessions_count = (
        TrainingCRMSession.objects.filter(scheduled_at__date=today)
        .exclude(
            status__in=[
                TrainingCRMSessionStatus.CANCELLED_CLIENT,
                TrainingCRMSessionStatus.CANCELLED_COACH,
            ]
        )
        .count()
    )

    week_sessions_count = TrainingCRMSession.objects.filter(
        scheduled_at__gte=now,
        scheduled_at__lte=week_ahead,
        status__in=[
            TrainingCRMSessionStatus.SCHEDULED,
            TrainingCRMSessionStatus.CONFIRMED,
        ],
    ).count()

    finance_agg = TrainingCRMSession.objects.aggregate(
        paid_total=Coalesce(
            Sum(
                "price",
                filter=Q(payment_status=TrainingCRMPaymentStatus.PAID),
            ),
            Value(Decimal("0.00")),
            output_field=DecimalField(max_digits=12, decimal_places=2),
        ),
        unpaid_total=Coalesce(
            Sum(
                "price",
                filter=Q(
                    payment_status=TrainingCRMPaymentStatus.UNPAID,
                    status=TrainingCRMSessionStatus.COMPLETED,
                ),
            ),
            Value(Decimal("0.00")),
            output_field=DecimalField(max_digits=12, decimal_places=2),
        ),
        completed_count=Count(
            "id",
            filter=Q(status=TrainingCRMSessionStatus.COMPLETED),
        ),
    )

    coaches_total = Coach.objects.count()
    coaches_active = Coach.objects.filter(is_active=True).count()
    trainings_total = Training.objects.count()
    trainings_active = Training.objects.filter(is_active=True).count()
    unlinked_enrollments_count = TrainingEnrollment.objects.filter(
        crm_client__isnull=True
    ).count()

    active_subscriptions_count = sum(
        1
        for sub in CoachSubscription.objects.filter(
            status__in=[
                CoachSubscriptionStatus.ACTIVE,
                CoachSubscriptionStatus.TRIAL,
            ]
        )
        if sub.is_currently_valid(now)
    )
    tariff_plans_count = CoachTariffPlan.objects.filter(is_active=True).count()

    upcoming_sessions = list(
        TrainingCRMSession.objects.filter(
            scheduled_at__date__gte=today,
        )
        .exclude(
            status__in=[
                TrainingCRMSessionStatus.CANCELLED_CLIENT,
                TrainingCRMSessionStatus.CANCELLED_COACH,
            ]
        )
        .select_related("client__player__user", "coach", "court")
        .order_by("scheduled_at")[:8]
    )

    recent_clients = list(
        TrainingCRMClient.objects.select_related("assigned_coach", "player__user")
        .annotate(sessions_total=Count("sessions"))
        .order_by("-updated_at")[:8]
    )

    return {
        "today": today,
        "billing": billing,
        "kpis": {
            "pending_enrollments": pending_enrollments_count,
            "total_enrollments": total_enrollments_count,
            "pending_coach_apps": pending_coach_apps_count,
            "clients_total": clients_total,
            "clients_active": clients_active,
            "due_contacts": due_contacts_count,
            "today_sessions": today_sessions_count,
            "week_sessions": week_sessions_count,
            "completed_sessions": finance_agg["completed_count"] or 0,
            "paid_total": finance_agg["paid_total"] or Decimal("0.00"),
            "unpaid_total": finance_agg["unpaid_total"] or Decimal("0.00"),
            "coaches_active": coaches_active,
            "coaches_total": coaches_total,
            "trainings_active": trainings_active,
            "trainings_total": trainings_total,
            "active_subscriptions": active_subscriptions_count,
            "tariff_plans": tariff_plans_count,
            "unlinked_enrollments": unlinked_enrollments_count,
        },
        "pending_enrollments_list": list(
            pending_enrollments_qs.order_by("-created_at")[:6]
        ),
        "pending_coach_apps_list": list(
            pending_coach_apps_qs.order_by("-created_at")[:6]
        ),
        "due_contacts_list": list(due_contacts_qs[:6]),
        "upcoming_sessions": upcoming_sessions,
        "recent_clients": recent_clients,
    }
