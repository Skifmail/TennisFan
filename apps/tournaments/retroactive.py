"""Ретроактивное управление прошедшими и ранее отменёнными турнирами.

Позволяет организатору без списания FT, без проверки будущих дат
и без отправки промежуточных уведомлений:
1. Восстановить отменённый или перевести прошедший несостоявшийся турнир в
   ретроактивный режим;
2. Найти ранее зарегистрированных / оплативших / снятых игроков для быстрого
   возврата в состав;
3. Вручную зафиксировать фактический статус оплаты каждого участника
   (на корте, онлайн, по тарифу / без взноса, без отметки) без списания FT и
   без отправки счетов и уведомлений.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, cast

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from loguru import logger

from apps.subscriptions.models import FancoinTransaction
from apps.users.models import Player

from .entry_payment import (
    active_onsite_payments,
    get_paid_entry_user_ids,
    get_tournament_entry_amount,
)
from .models import (
    Match,
    PairingMode,
    Tournament,
    TournamentEntryPayment,
    TournamentOnsitePayment,
    TournamentPostpaymentInvoice,
    TournamentRegistrationCoverage,
    TournamentStatus,
)

User = get_user_model()

RetroactivePaymentState = Literal[
    "onsite_received",
    "online_paid",
    "covered_admin",
    "unpaid",
]

RETROACTIVE_PAYMENT_CHOICES: tuple[tuple[RetroactivePaymentState, str], ...] = (
    ("onsite_received", "Оплачено на корте (₽)"),
    ("online_paid", "Оплачено онлайн (₽)"),
    ("covered_admin", "Без взноса / покрыто (админ)"),
    ("unpaid", "Без отметки оплаты"),
)


class RetroactiveTournamentError(ValueError):
    """Ошибка операции ретроактивного управления турниром."""


@dataclass(frozen=True)
class FormerParticipantCandidate:
    """Ранее связанный с турниром игрок, которого сейчас нет в составе."""

    player: Player
    display_name: str
    reason: str


def can_enable_retroactive_mode(tournament: Tournament) -> bool:
    """Проверить, можно ли перевести турнир в ретроактивный режим.

    Доступно для:
    - любого отменённого турнира (если ещё не завершён);
    - незапущенного турнира (``bracket_generated=False``), у которого дата
      начала или дедлайн регистрации уже в прошлом (или окно постоплаты
      открыто/истекло);
    - незапущенного турнира в статусе UPCOMING/ACTIVE (чтобы организатор мог
      вручную внести уже сыгранный вживую турнир в любой момент).

    Args:
        tournament: Турнир.

    Returns:
        bool: ``True``, если включение ретроактивного режима допустимо.
    """
    if tournament.status == TournamentStatus.COMPLETED:
        return False
    if tournament.status == TournamentStatus.CANCELLED:
        return True
    if tournament.is_retroactive:
        return False
    if not tournament.bracket_generated:
        return True
    return False


def is_past_unstarted_tournament(tournament: Tournament) -> bool:
    """Проверить, прошли ли дата старта или дедлайн у незапущенного турнира.

    Args:
        tournament: Турнир.

    Returns:
        bool: ``True``, если дата старта или дедлайн уже позади.
    """
    if tournament.bracket_generated or tournament.status == TournamentStatus.COMPLETED:
        return False
    now = timezone.now()
    if tournament.registration_deadline and tournament.registration_deadline <= now:
        return True
    if tournament.start_date and tournament.start_date <= timezone.localdate():
        return True
    return False


@transaction.atomic
def enable_retroactive_mode(tournament: Tournament) -> Tournament:
    """Восстановить турнир и включить ретроактивный режим без уведомлений.

    Что делает:
    - Не списывает FT и не откатывает возвраты, выполненные при отмене.
    - Не требует будущих дат начала или дедлайна регистрации.
    - Закрывает висящие PENDING-инвойсы постоплаты (без уведомлений) и сбрасывает
      флаг ``postpayment_decision_required_at``.
    - Ставит ``is_retroactive=True``, ``pairing_mode=MANUAL``,
      ``manual_started_at=now``, ``bracket_generated=True``, ``status=ACTIVE``.
    - Не отправляет никаких уведомлений участникам.

    Args:
        tournament: Турнир для перевода в ретроактивный режим.

    Returns:
        Tournament: Обновлённый турнир.

    Raises:
        RetroactiveTournamentError: Если турнир уже завершён или уже запущен
            в обычном автоматическом режиме с матчами.
    """
    locked = cast(
        Tournament,
        Tournament.objects.select_for_update().get(pk=tournament.pk),
    )
    if locked.status == TournamentStatus.COMPLETED:
        raise RetroactiveTournamentError(
            "Завершённый турнир нельзя перевести в режим ручного ввода."
        )
    if locked.is_retroactive and locked.status != TournamentStatus.CANCELLED:
        return locked
    if locked.bracket_generated and locked.status != TournamentStatus.CANCELLED:
        raise RetroactiveTournamentError(
            "У турнира уже сформирована сетка. Режим ручного ввода включается "
            "для отменённых или ещё не запущенных турниров."
        )

    now = timezone.now()
    # Закрываем старые незавершённые инвойсы постоплаты без уведомлений.
    locked.postpayment_invoices.filter(
        status=TournamentPostpaymentInvoice.Status.PENDING
    ).update(status=TournamentPostpaymentInvoice.Status.CANCELLED)

    # Очищаем незавершённые слоты снятий (если ранее были).
    locked.is_retroactive = True
    locked.pairing_mode = PairingMode.MANUAL
    locked.manual_started_at = locked.manual_started_at or now
    locked.bracket_generated = True
    locked.status = TournamentStatus.ACTIVE
    locked.insufficient_participants_notified_at = None
    locked.postpayment_decision_required_at = None
    locked.save(
        update_fields=[
            "is_retroactive",
            "pairing_mode",
            "manual_started_at",
            "bracket_generated",
            "status",
            "insufficient_participants_notified_at",
            "postpayment_decision_required_at",
            "updated_at",
        ]
    )

    logger.info(
        "Retroactive mode enabled for tournament {} (pk={}), FT untouched, no notifications sent",
        locked.slug,
        locked.pk,
    )
    return locked


def _current_roster_user_ids(tournament: Tournament) -> set[int]:
    """Вернуть множество user_id всех участников, которые сейчас в составе."""
    if tournament.is_doubles():
        ids: set[int] = set()
        for p1_uid, p2_uid in tournament.teams.values_list(
            "player1__user_id", "player2__user_id"
        ):
            if p1_uid:
                ids.add(int(p1_uid))
            if p2_uid:
                ids.add(int(p2_uid))
        return ids
    return {
        int(uid)
        for uid in tournament.participants.values_list("user_id", flat=True)
        if uid
    }


def find_former_participants(
    tournament: Tournament,
) -> list[FormerParticipantCandidate]:
    """Найти игроков, ранее связанных с турниром, но отсутствующих в составе.

    Ищет по всем следам участия:
    - ``TournamentEntryPayment`` (оплачивали взнос онлайн);
    - ``TournamentOnsitePayment`` (выбирали или вносили оплату на корте);
    - ``TournamentPostpaymentInvoice`` (получали счёт постоплаты);
    - ``TournamentRegistrationCoverage`` (имели покрытие тарифом/FT);
    - ``TournamentEntryRefundRequest`` (удалялись ранее с заявкой на возврат);
    - ``FancoinTransaction`` по этому турниру (списание или возврат FT при отмене);
    - ``Match`` по этому турниру (если уже числятся в старых матчах).

    Args:
        tournament: Турнир.

    Returns:
        list[FormerParticipantCandidate]: Список кандидатов для быстрого возврата.
    """
    current_uids = _current_roster_user_ids(tournament)
    reasons_by_uid: dict[int, list[str]] = {}

    def _add(user_ids: set[int], label: str) -> None:
        for uid in user_ids:
            if uid and uid not in current_uids:
                bucket = reasons_by_uid.setdefault(uid, [])
                if label not in bucket:
                    bucket.append(label)

    _add(
        set(tournament.entry_payments.values_list("user_id", flat=True)),
        "оплата онлайн",
    )
    _add(
        set(tournament.onsite_payments.values_list("user_id", flat=True)),
        "оплата на корте",
    )
    _add(
        set(tournament.postpayment_invoices.values_list("user_id", flat=True)),
        "счёт постоплаты",
    )
    _add(
        set(tournament.registration_coverages.values_list("user_id", flat=True)),
        "покрытие регистрации",
    )
    _add(
        set(tournament.entry_refund_requests.values_list("user_id", flat=True)),
        "заявка на возврат",
    )
    _add(
        set(
            FancoinTransaction.objects.filter(tournament=tournament).values_list(
                "user_id", flat=True
            )
        ),
        "операция FT",
    )

    if not reasons_by_uid:
        return []

    players = (
        Player.objects.filter(user_id__in=reasons_by_uid.keys(), is_bye=False)
        .select_related("user")
        .order_by("user__last_name", "user__first_name", "pk")
    )
    return [
        FormerParticipantCandidate(
            player=player,
            display_name=player.get_display_name(),
            reason=", ".join(reasons_by_uid.get(player.user_id, [])),
        )
        for player in players
    ]


def get_participant_retroactive_payment_state(
    tournament: Tournament,
    user_id: int,
) -> RetroactivePaymentState:
    """Определить текущий ключ статуса оплаты участника для селекта в пульте.

    Args:
        tournament: Турнир.
        user_id: ID пользователя.

    Returns:
        RetroactivePaymentState: Код текущего статуса оплаты.
    """
    if tournament.registration_coverages.filter(user_id=user_id).exists():
        return "covered_admin"
    if user_id in get_paid_entry_user_ids(tournament):
        return "online_paid"
    if (
        active_onsite_payments(tournament)
        .filter(user_id=user_id, status=TournamentOnsitePayment.Status.RECEIVED)
        .exists()
    ):
        return "onsite_received"
    return "unpaid"


@transaction.atomic
def set_retroactive_payment_status(
    tournament: Tournament,
    user,
    state: RetroactivePaymentState,
    *,
    actor=None,
    amount: Decimal | None = None,
) -> str:
    """Вручную установить статус оплаты участника в ретроактивном турнире.

    Никогда не списывает и не возвращает FT, не создаёт платёжных инвойсов и
    не отправляет уведомлений. Соблюдает все ограничения целостности БД
    (включая ``uniq_active_tournament_onsite_payment`` и
    ``tournament_onsite_receipt_timestamp``).

    Args:
        tournament: Ретроактивный турнир.
        user: Пользователь участника.
        state: Целевой статус (``onsite_received``, ``online_paid``,
            ``covered_admin``, ``unpaid``).
        actor: Организатор/администратор, фиксирующий оплату.
        amount: Сумма взноса (если не указана, берётся расчётный взнос турнира).

    Returns:
        str: Человекочитаемое описание результата.

    Raises:
        RetroactiveTournamentError: При неверном статусе или не ретроактивном турнире.
    """
    locked = cast(
        Tournament,
        Tournament.objects.select_for_update().get(pk=tournament.pk),
    )
    if not locked.is_retroactive:
        raise RetroactiveTournamentError(
            "Ручная установка статуса оплаты доступна только в режиме ручного ввода."
        )
    if locked.status == TournamentStatus.COMPLETED:
        raise RetroactiveTournamentError(
            "Турнир уже завершён — изменение статусов оплаты закрыто."
        )
    valid_states = {choice[0] for choice in RETROACTIVE_PAYMENT_CHOICES}
    if state not in valid_states:
        raise RetroactiveTournamentError("Указан неизвестный статус оплаты.")

    now = timezone.now()
    resolved_amount = (
        max(Decimal(amount), Decimal("0")).quantize(Decimal("0.01"))
        if amount is not None
        else get_tournament_entry_amount(locked, user)
    )

    def _close_active_onsite(target_status: object, reason: str) -> None:
        # CheckConstraint требует received_at IS NULL для всех статусов != received.
        locked.onsite_payments.filter(
            user=user,
            status__in=(
                TournamentOnsitePayment.Status.EXPECTED,
                TournamentOnsitePayment.Status.RECEIVED,
            ),
        ).update(
            status=target_status,
            received_at=None,
            received_by=None,
            closed_at=now,
            closed_reason=reason,
        )

    def _cancel_pending_invoices() -> None:
        locked.postpayment_invoices.filter(
            user=user,
            status=TournamentPostpaymentInvoice.Status.PENDING,
        ).update(status=TournamentPostpaymentInvoice.Status.CANCELLED)

    if state == "onsite_received":
        locked.registration_coverages.filter(user=user).delete()
        locked.entry_payments.filter(user=user).delete()
        _cancel_pending_invoices()
        existing_onsite = (
            locked.onsite_payments.select_for_update()
            .filter(
                user=user,
                status__in=(
                    TournamentOnsitePayment.Status.EXPECTED,
                    TournamentOnsitePayment.Status.RECEIVED,
                ),
            )
            .first()
        )
        if existing_onsite is not None:
            existing_onsite.amount = resolved_amount
            existing_onsite.status = TournamentOnsitePayment.Status.RECEIVED
            existing_onsite.received_at = existing_onsite.received_at or now
            existing_onsite.received_by = actor or existing_onsite.received_by
            existing_onsite.closed_at = None
            existing_onsite.closed_reason = ""
            existing_onsite.save(
                update_fields=[
                    "amount",
                    "status",
                    "received_at",
                    "received_by",
                    "closed_at",
                    "closed_reason",
                ]
            )
        else:
            TournamentOnsitePayment.objects.create(
                tournament=locked,
                user=user,
                amount=resolved_amount,
                status=TournamentOnsitePayment.Status.RECEIVED,
                received_at=now,
                received_by=actor,
            )
        label = "Оплачено на корте (₽)"

    elif state == "online_paid":
        locked.registration_coverages.filter(user=user).delete()
        _close_active_onsite(
            TournamentOnsitePayment.Status.REPLACED, "retroactive_online_paid"
        )
        _cancel_pending_invoices()
        # Обновляем paid_at на now, чтобы перекрыть возможную старую запись о возврате.
        TournamentEntryPayment.objects.update_or_create(
            tournament=locked,
            user=user,
            defaults={"paid_at": now},
        )
        label = "Оплачено онлайн (₽)"

    elif state == "covered_admin":
        locked.entry_payments.filter(user=user).delete()
        _close_active_onsite(
            TournamentOnsitePayment.Status.CANCELLED, "retroactive_covered_admin"
        )
        _cancel_pending_invoices()
        TournamentRegistrationCoverage.objects.update_or_create(
            tournament=locked,
            user=user,
            defaults={
                "coverage_type": TournamentRegistrationCoverage.CoverageType.ADMIN_GRANTED,
            },
        )
        label = "Выдано администратором / без взноса"

    else:  # unpaid
        locked.registration_coverages.filter(user=user).delete()
        locked.entry_payments.filter(user=user).delete()
        _close_active_onsite(
            TournamentOnsitePayment.Status.CANCELLED, "retroactive_unpaid"
        )
        _cancel_pending_invoices()
        # Если ранее был PAID-инвойс постоплаты, не удаляем историю, но статус
        # оплаты в таблице по-прежнему будет учитывать PAID-инвойсы; для ручного
        # сброса помечаем его как CANCELLED только если нужно обнулить в ретро-режиме.
        locked.postpayment_invoices.filter(
            user=user,
            status=TournamentPostpaymentInvoice.Status.PAID,
        ).update(status=TournamentPostpaymentInvoice.Status.CANCELLED)
        label = "Без отметки оплаты"

    logger.info(
        "Retroactive payment status updated: tournament={} user={} state={} by={}",
        locked.slug,
        user.pk,
        state,
        getattr(actor, "pk", None),
    )
    return label


def player_has_matches_in_tournament(tournament: Tournament, player_id: int) -> bool:
    """Проверить, участвует ли игрок хотя бы в одном матче турнира."""
    return bool(
        Match.objects.filter(tournament=tournament)
        .filter(
            Q(player1_id=player_id)
            | Q(player2_id=player_id)
            | Q(team1__player1_id=player_id)
            | Q(team1__player2_id=player_id)
            | Q(team2__player1_id=player_id)
            | Q(team2__player2_id=player_id)
        )
        .exists()
    )


def team_has_matches_in_tournament(tournament: Tournament, team_id: int) -> bool:
    """Проверить, участвует ли команда хотя бы в одном матче турнира."""
    return bool(
        Match.objects.filter(tournament=tournament)
        .filter(Q(team1_id=team_id) | Q(team2_id=team_id))
        .exists()
    )


def is_draft_retroactive_tournament(tournament: Tournament | None) -> bool:
    """Проверить, находится ли турнир в черновом ручном вводе (ещё не завершён).

    Пока ретроактивный турнир не переведён в ``COMPLETED``, его матчи не
    должны светиться на публичных страницах, в профилях игроков и не должны
    изменять рейтинг/статистику до явного завершения турнира.
    """
    return bool(
        tournament is not None
        and tournament.is_retroactive
        and tournament.status != TournamentStatus.COMPLETED
    )


def exclude_draft_retroactive_matches(qs):
    """Исключить из QuerySet матчи незавершённых ретроактивных турниров."""
    return qs.exclude(
        Q(tournament__is_retroactive=True)
        & ~Q(tournament__status=TournamentStatus.COMPLETED)
    )


def finalize_retroactive_matches_stats(tournament: Tournament) -> int:
    """Начислить статистику и FAN-рейтинг по отложенным матчам ретро-турнира.

    Вызывается при переходе ретроактивного турнира в статус ``COMPLETED``.
    Проходит по всем завершённым матчам с ``rating_status=PENDING`` в порядке
    этапов и раундов и запускает стандартный пересчёт статистики и рейтинга.

    Args:
        tournament: Завершённый ретроактивный турнир.

    Returns:
        int: Количество обработанных матчей.
    """
    if not tournament.is_retroactive or tournament.status != TournamentStatus.COMPLETED:
        return 0

    pending_matches = list(
        Match.objects.filter(
            tournament=tournament,
            status__in=(Match.MatchStatus.COMPLETED, Match.MatchStatus.WALKOVER),
            rating_status=Match.RatingCalcStatus.PENDING,
        )
        .select_related("manual_stage")
        .order_by("manual_stage__order", "round_index", "round_order", "pk")
    )
    processed = 0
    for match in pending_matches:
        match.tournament = tournament
        match._retroactive_finalization = True
        match.save()
        processed += 1

    if processed:
        try:
            from django.core.cache import cache

            cache.delete("home_hero_stats:v4")
        except Exception:
            pass
        logger.info(
            "Finalized %d deferred retroactive matches for tournament %s",
            processed,
            tournament.slug,
        )
    return processed
