"""Сервисные функции подготовки контекста для единого раздела «Игроки» в админке."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.db.models import Count, Q, Sum
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from apps.tournaments.postpayment import phone_to_tel_href

from .models import NtrpTestResult, Player, SocialIdentity, User
from .skill_levels import skill_with_ntrp

_PAYMENT_STATUS_LABELS: dict[str, str] = {
    "succeeded": "Оплачено",
    "pending": "Ожидает оплаты",
    "waiting_for_capture": "Ожидает списания",
    "canceled": "Отменён",
    "cancelled": "Отменён",
    "refunded": "Возврат",
}


def _display(obj: Any, attr_name: str) -> str:
    """Вызвать динамический метод ``get_*_display`` Django-модели с чистой типизацией."""
    fn = getattr(obj, attr_name)
    return str(fn())


def _safe_reverse(viewname: str, args: list[Any] | None = None) -> str:
    """Безопасно построить URL по имени маршрута или вернуть пустую строку.

    Args:
        viewname: Имя маршрута Django.
        args: Позиционные аргументы маршрута.

    Returns:
        Строка URL или пустая строка, если маршрут недоступен.
    """
    try:
        return str(reverse(viewname, args=args))
    except NoReverseMatch:
        return ""


def _initials_for_user(user: User) -> str:
    """Сформировать инициалы для заглушки аватара.

    Args:
        user: Экземпляр пользователя.

    Returns:
        Две или одна заглавная буква имени/фамилии либо email.
    """
    first = (user.first_name or "").strip()
    last = (user.last_name or "").strip()
    if last and first:
        return f"{last[0]}{first[0]}".upper()
    if first:
        return first[:2].upper()
    if last:
        return last[:2].upper()
    email = (user.email or "").strip()
    return email[:2].upper() if email else "ИГ"


def build_players_changelist_summary() -> dict[str, Any]:
    """Построить сводные счётчики для шапки раздела «Игроки».

    Returns:
        Словарь с KPI-показателями по базе игроков и аккаунтов.
    """
    now = timezone.now()
    base_qs = Player.objects.filter(is_bye=False)
    agg = base_qs.aggregate(
        total=Count("id"),
        verified=Count("id", filter=Q(is_verified=True)),
        unverified=Count("id", filter=Q(is_verified=False)),
        staff=Count("id", filter=Q(user__is_staff=True)),
        inactive=Count("id", filter=Q(user__is_active=False)),
        paid_subscriptions=Count(
            "id",
            filter=(
                Q(user__subscription__is_active=True)
                & ~Q(user__subscription__tier__name="free")
                & (
                    Q(user__subscription__end_date__isnull=True)
                    | Q(user__subscription__end_date__gt=now)
                )
            ),
        ),
    )
    unlinked_users_count = User.objects.filter(player__isnull=True).count()
    return {
        "total": agg["total"] or 0,
        "verified": agg["verified"] or 0,
        "unverified": agg["unverified"] or 0,
        "paid_subscriptions": agg["paid_subscriptions"] or 0,
        "staff": agg["staff"] or 0,
        "inactive": agg["inactive"] or 0,
        "unlinked_users_count": unlinked_users_count,
    }


def get_unlinked_users_list() -> list[dict[str, Any]]:
    """Вернуть список технических/системных аккаунтов User без профиля Player.

    Returns:
        Список словарей с данными аккаунтов и ссылками управления.
    """
    users = list(
        User.objects.filter(player__isnull=True).order_by("-is_staff", "-date_joined")
    )
    items: list[dict[str, Any]] = []
    for account in users:
        full_name = account.get_full_name().strip()
        items.append(
            {
                "id": account.pk,
                "email": account.email or "Без email",
                "full_name": full_name or "Имя не указано",
                "phone": account.phone or "",
                "is_staff": account.is_staff,
                "is_superuser": account.is_superuser,
                "is_active": account.is_active,
                "date_joined": account.date_joined,
                "last_login": account.last_login,
                "last_seen_at": account.effective_last_seen_at,
                "edit_user_url": _safe_reverse("admin:users_user_change", [account.pk]),
                "create_player_url": _safe_reverse(
                    "admin:users_player_create_from_user", [account.pk]
                ),
            }
        )
    return items


def _format_match_score(match: Any) -> str:
    """Собрать человекочитаемую строку счёта по сетам матча.

    Args:
        match: Экземпляр ``Match``.

    Returns:
        Строка счёта (например, ``6:4, 6:2``) или ``—``.
    """
    sets: list[str] = []
    for s1, s2 in (
        (match.player1_set1, match.player2_set1),
        (match.player1_set2, match.player2_set2),
        (match.player1_set3, match.player2_set3),
    ):
        if s1 is not None and s2 is not None:
            sets.append(f"{s1}:{s2}")
    return ", ".join(sets) if sets else "—"


def build_player_card_context(player: Player) -> dict[str, Any]:
    """Собрать полный информационный контекст единой карточки игрока.

    Объединяет данные аккаунта ``User``, профиля ``Player``, подписок, сохранённых
    карт, платежей, юридических фиксаций, социальных привязок, турниров, матчей
    и результатов теста NTRP.

    Args:
        player: Экземпляр игрока, открытый в админке.

    Returns:
        Словарь данных для шаблона ``admin/users/player/change_form.html``.
    """
    from apps.core.models import LegalAcceptanceLog, TelegramTransferConsentLog
    from apps.payments.models import PaymentRecord, SavedPaymentMethod
    from apps.tournaments.models import Match

    user = player.user
    full_name = user.get_full_name().strip()
    display_title = full_name or user.email or f"Игрок #{player.pk}"
    phone = (user.phone or "").strip()

    avatar_url = ""
    if player.avatar:
        try:
            avatar_url = player.avatar.url
        except ValueError:
            avatar_url = ""

    # Социальные аккаунты входа
    social_identities = [
        {
            "provider_code": item.provider,
            "provider_label": _display(item, "get_provider_display"),
            "subject": item.subject,
            "created_at": item.created_at,
        }
        for item in SocialIdentity.objects.filter(user=user).order_by("created_at")
    ]

    # Подписка и баланс FT (без создания побочных записей в БД при простом просмотре)
    subscription_data: dict[str, Any]
    try:
        sub = user.subscription
    except Exception:
        sub = None

    if sub is not None:
        is_paid_tier = not getattr(sub.tier, "is_free_tier", sub.tier.name == "free")
        is_valid = bool(sub.is_valid()) if hasattr(sub, "is_valid") else sub.is_active
        subscription_data = {
            "exists": True,
            "id": sub.pk,
            "tier_name": sub.tier.get_name_display(),
            "is_paid": is_paid_tier,
            "is_valid": is_valid,
            "status_display": sub.status_display,
            "start_date": sub.start_date,
            "end_date": sub.end_date,
            "cancelled_at": sub.cancelled_at,
            "fancoin_balance": sub.fancoin_balance,
            "purchase_city": sub.purchase_city or "",
            "admin_url": _safe_reverse(
                "admin:subscriptions_usersubscription_change", [sub.pk]
            ),
        }
    else:
        add_sub_url = _safe_reverse("admin:subscriptions_usersubscription_add")
        if add_sub_url:
            add_sub_url = f"{add_sub_url}?user={user.pk}"
        subscription_data = {
            "exists": False,
            "tier_name": "Бесплатный (не создана)",
            "is_paid": False,
            "is_valid": False,
            "status_display": "Подписка не оформлялась",
            "start_date": None,
            "end_date": None,
            "cancelled_at": None,
            "fancoin_balance": 0,
            "purchase_city": "",
            "admin_url": add_sub_url,
        }

    # Сохранённые способы оплаты
    saved_methods = [
        {
            "label": str(method),
            "is_active": method.is_active,
            "for_subscriptions": method.is_default_for_subscriptions,
            "for_clubs": bool(
                method.is_default_for_club_plans or method.is_default_for_club_fees
            ),
            "club_name": method.club.name if method.club is not None else "",
            "created_at": method.created_at,
        }
        for method in SavedPaymentMethod.objects.filter(user=user)
        .select_related("club")
        .order_by("-created_at")
    ]

    # Платежи
    payments_qs = PaymentRecord.objects.filter(user=user).order_by("-paid_at")
    payment_agg = payments_qs.aggregate(
        total=Sum("amount"),
        total_count=Count("id"),
        subscriptions_count=Count("id", filter=Q(payment_type="subscription")),
        tournaments_count=Count("id", filter=Q(payment_type="tournament")),
        donations_count=Count("id", filter=Q(payment_type="donation")),
    )
    recent_payments = [
        {
            "id": p.pk,
            "paid_at": p.paid_at,
            "amount": p.amount,
            "currency": p.currency,
            "type_label": _display(p, "get_payment_type_display"),
            "item_label": p.item_label or "Без названия",
            "status": p.status,
            "status_label": _PAYMENT_STATUS_LABELS.get(p.status, p.status),
            "is_recurring": p.is_recurring,
            "admin_url": _safe_reverse("admin:payments_paymentrecord_change", [p.pk]),
        }
        for p in payments_qs[:10]
    ]
    payments_list_url = _safe_reverse("admin:payments_paymentrecord_changelist")
    if payments_list_url and user.email:
        payments_list_url = f"{payments_list_url}?q={user.email}"

    methods_list_url = _safe_reverse("admin:payments_savedpaymentmethod_changelist")
    if methods_list_url and user.email:
        methods_list_url = f"{methods_list_url}?q={user.email}"

    # Юридические согласия
    legal_site_logs = [
        {
            "document": _display(log, "get_document_slug_display"),
            "accepted_at": log.accepted_at,
            "version": log.document_version,
            "source": log.source,
            "ip_address": log.ip_address or "не указан",
        }
        for log in LegalAcceptanceLog.objects.filter(user=user).order_by(
            "-accepted_at"
        )[:10]
    ]
    legal_telegram_logs = [
        {
            "consented_at": log.consented_at,
            "version": log.consent_version,
            "ip_address": log.ip_address or "не указан",
        }
        for log in TelegramTransferConsentLog.objects.filter(user=user).order_by(
            "-consented_at"
        )[:5]
    ]

    # Турниры и недавние матчи игрока
    player_any: Any = player
    tournaments_qs = player_any.tournaments.order_by("-start_date", "-id")
    tournaments_count = int(tournaments_qs.count())
    recent_tournaments = [
        {
            "id": t.pk,
            "name": t.name,
            "start_date": t.start_date,
            "city": t.city,
            "status_label": _display(t, "get_status_display"),
            "admin_url": _safe_reverse("admin:tournaments_tournament_change", [t.pk]),
        }
        for t in tournaments_qs[:8]
    ]

    matches_qs = (
        Match.objects.filter(
            Q(player1=player)
            | Q(player2=player)
            | Q(team1__player1=player)
            | Q(team1__player2=player)
            | Q(team2__player1=player)
            | Q(team2__player2=player)
        )
        .select_related(
            "tournament",
            "player1__user",
            "player2__user",
            "team1__player1__user",
            "team1__player2__user",
            "team2__player1__user",
            "team2__player2__user",
        )
        .distinct()
        .order_by("-completed_datetime", "-scheduled_datetime", "-pk")
    )
    recent_matches: list[dict[str, Any]] = []
    for m in matches_qs[:8]:
        is_side1 = bool(
            m.player1_id == player.pk
            or (m.team1_id and player.pk in (m.team1.player1_id, m.team1.player2_id))
        )
        won: bool | None = None
        if m.status in (Match.MatchStatus.COMPLETED, Match.MatchStatus.WALKOVER):
            if m.winner_id:
                won = (
                    (m.winner_id == m.player1_id)
                    if is_side1
                    else (m.winner_id == m.player2_id)
                )
            elif m.winner_team_id:
                won = (
                    (m.winner_team_id == m.team1_id)
                    if is_side1
                    else (m.winner_team_id == m.team2_id)
                )
        delta = m.rating_delta_player1 if is_side1 else m.rating_delta_player2
        recent_matches.append(
            {
                "id": m.pk,
                "title": str(m),
                "context_label": (
                    m.tournament.name if m.tournament is not None else "Спарринг"
                ),
                "score": _format_match_score(m),
                "status_label": _display(m, "get_status_display"),
                "won": won,
                "fan_delta": delta,
                "date": m.completed_datetime or m.scheduled_datetime,
                "admin_url": _safe_reverse("admin:tournaments_match_change", [m.pk]),
            }
        )

    # Результаты теста NTRP
    ntrp_tests: list[dict[str, Any]] = []
    for test in NtrpTestResult.objects.filter(player=player).order_by("-created_at"):
        parsed_answers: list[dict[str, Any]] = []
        for raw in test.answers or []:
            idx = raw.get("index")
            parsed_answers.append(
                {
                    "num": idx + 1 if isinstance(idx, int) else "—",
                    "score": raw.get("option_score"),
                    "question": raw.get("question") or "",
                    "answer": raw.get("option_label") or "",
                }
            )
        ntrp_tests.append(
            {
                "id": test.pk,
                "created_at": test.created_at,
                "source_label": _display(test, "get_source_display"),
                "total_score": test.total_score,
                "level": test.level,
                "starting_points": test.starting_points,
                "applied_to_rating": test.applied_to_rating,
                "answers": parsed_answers,
            }
        )

    calculated_age = player.calculated_age
    has_usable_password = user.has_usable_password()

    return {
        "player": player,
        "account": user,
        "display_title": display_title,
        "initials": _initials_for_user(user),
        "avatar_url": avatar_url,
        "country_flag": player.country_flag_emoji,
        "country_name": player.country_display_name,
        "city": player.city or "",
        "calculated_age": calculated_age,
        "joined_at": player.joined_platform_at,
        "last_seen_at": user.effective_last_seen_at,
        "is_online_now": player.is_online_now,
        "skill_label": (
            skill_with_ntrp(player.skill_level) if player.skill_level else "—"
        ),
        "win_rate": player.win_rate,
        "phone": phone,
        "tel_href": phone_to_tel_href(phone),
        "telegram_url": player.telegram_url,
        "whatsapp_url": player.whatsapp_url,
        "max_url": player.max_url,
        "public_profile_url": (
            _safe_reverse("profile", [player.pk]) if not player.is_bye else ""
        ),
        "crm_url": (
            _safe_reverse("admin:users_playercrm_change", [player.pk])
            if not player.is_bye
            else ""
        ),
        "password_change_url": _safe_reverse(
            "admin:auth_user_password_change", [user.pk]
        ),
        "has_usable_password": has_usable_password,
        "social_identities": social_identities,
        "subscription": subscription_data,
        "saved_methods": saved_methods,
        "methods_list_url": methods_list_url,
        "payments": {
            "total_paid": payment_agg["total"] or Decimal("0"),
            "total_count": payment_agg["total_count"] or 0,
            "subscriptions_count": payment_agg["subscriptions_count"] or 0,
            "tournaments_count": payment_agg["tournaments_count"] or 0,
            "donations_count": payment_agg["donations_count"] or 0,
            "recent": recent_payments,
            "all_url": payments_list_url,
        },
        "legal": {
            "site": legal_site_logs,
            "telegram": legal_telegram_logs,
            "total_count": len(legal_site_logs) + len(legal_telegram_logs),
        },
        "tournaments_count": tournaments_count,
        "recent_tournaments": recent_tournaments,
        "recent_matches": recent_matches,
        "ntrp_tests": ntrp_tests,
    }
