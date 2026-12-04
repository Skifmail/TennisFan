"""Самостоятельная отмена записи на турнир и снятие после старта.

Игрок управляет своей регистрацией из личного кабинета: до старта запись
удаляется с возвратом лимита/FT и заявкой на возврат денег, после старта
кругового турнира используется штатное снятие с тех. победами соперникам.

Вызывается из:
- apps/users/my_applications.py — кнопки «Отменить запись» и «Сняться»;
- apps/clubs/views/dashboard.py — клубная отмена записи.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, cast

from django.db import models, transaction
from django.utils import timezone

from apps.subscriptions.fancoin import TOURNAMENT_REGISTRATION_COST
from apps.subscriptions.models import FancoinTransaction

from .entry_payment import (
    cancel_pending_entry_invoice,
    close_expected_onsite_payments,
    create_entry_refund_request,
    create_onsite_refund_request,
    get_online_entry_payment_amount,
)
from .models import (
    Tournament,
    TournamentOnsitePayment,
    TournamentPostpaymentInvoice,
    TournamentRegistrationCoverage,
    TournamentStatus,
    TournamentTeam,
    TournamentWithdrawal,
)

if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser

    from apps.clubs.models import ClubMember
    from apps.users.models import Player, User

ROUND_ROBIN_FORMAT = "round_robin"

# Статусы, в которых турнир уже идёт: запись удалить нельзя, только сняться.
LIVE_STATUSES = (
    TournamentStatus.ACTIVE,
    TournamentStatus.GROUP_STAGE,
    TournamentStatus.PLAYOFFS,
)


@dataclass(frozen=True, slots=True)
class RegistrationCancelResult:
    """Итог отмены записи для формирования сообщения пользователю.

    Attributes:
        ok: Удалось ли отменить запись.
        message: Готовая фраза для ``messages``.
        refunded_ft: Вернули ли FANcoin за слот подписки.
        restored_limit: Восстановили ли лимит клубного тарифа.
        refunded_to_balance: Зачислили ли деньги на баланс клуба.
        refund_request_created: Создана ли заявка на ручной возврат денег.
    """

    ok: bool
    message: str
    refunded_ft: bool = False
    restored_limit: bool = False
    refunded_to_balance: bool = False
    refund_request_created: bool = False


@dataclass(frozen=True, slots=True)
class RegistrationRefundPreview:
    """Что игрок получит при отмене записи до старта.

    Attributes:
        fancoin: Сколько FANcoin вернётся на баланс.
        restores_club_limit: Вернётся ли слот клубного тарифа.
        balance_refund: Сумма, которая вернётся на баланс клуба.
        manual_refund: Сумма, для возврата которой нужна заявка организатору.
        cancels_expected_payment: Будет ли отменён ожидаемый взнос на корте.
        cancels_postpayment_invoice: Будет ли отменён неоплаченный счёт.
    """

    fancoin: int = 0
    restores_club_limit: bool = False
    balance_refund: Decimal | None = None
    manual_refund: Decimal | None = None
    cancels_expected_payment: bool = False
    cancels_postpayment_invoice: bool = False


def is_player_registered(tournament: Tournament, player: Player) -> bool:
    """Проверить участие игрока в одиночном или парном турнире.

    Args:
        tournament: Турнир.
        player: Игрок.

    Returns:
        bool: ``True``, если игрок есть среди участников или в паре.
    """
    if tournament.participants.filter(pk=player.pk).exists():
        return True
    if not tournament.is_doubles():
        return False
    return bool(
        tournament.teams.filter(
            models.Q(player1=player) | models.Q(player2=player)
        ).exists()
    )


def get_player_team(tournament: Tournament, player: Player) -> TournamentTeam | None:
    """Найти пару игрока в парном турнире.

    Args:
        tournament: Турнир.
        player: Игрок.

    Returns:
        TournamentTeam | None: Пара или ``None``, если её нет.
    """
    if not tournament.is_doubles():
        return None
    return cast(
        TournamentTeam | None,
        tournament.teams.filter(player1=player).first()
        or tournament.teams.filter(player2=player).first(),
    )


def _start_already_passed(tournament: Tournament) -> bool:
    """Проверить, что объявленный старт турнира уже наступил."""
    start = tournament.get_start_datetime()
    if start is not None:
        return bool(start <= timezone.now())
    if tournament.start_date is None:
        return False
    return bool(tournament.start_date < timezone.localdate())


def get_cancel_block_reason(tournament: Tournament, player: Player) -> str | None:
    """Вернуть причину, по которой запись нельзя отменить самостоятельно.

    Args:
        tournament: Турнир.
        player: Игрок.

    Returns:
        str | None: Текст запрета или ``None``, если отмена доступна.
    """
    if not is_player_registered(tournament, player):
        return "Вы не зарегистрированы на этот турнир."
    if tournament.status in (TournamentStatus.CANCELLED, TournamentStatus.COMPLETED):
        return "Турнир уже завершён или отменён."
    if getattr(tournament, "bracket_generated", False):
        return "После формирования групп или сетки отмена записи недоступна."
    if tournament.postpayment_window_started_at is not None:
        return "Состав участников уже зафиксирован: открылось окно постоплаты."
    if tournament.status != TournamentStatus.UPCOMING:
        return "Турнир уже начался — отменить запись нельзя."
    if _start_already_passed(tournament):
        return "Турнир уже начался — отменить запись нельзя."
    return None


def get_withdraw_block_reason(tournament: Tournament, player: Player) -> str | None:
    """Вернуть причину, по которой нельзя сняться после старта.

    Args:
        tournament: Турнир.
        player: Игрок.

    Returns:
        str | None: Текст запрета или ``None``, если снятие доступно.
    """
    if not is_player_registered(tournament, player):
        return "Вы не зарегистрированы на этот турнир."
    if getattr(tournament, "format", None) != ROUND_ROBIN_FORMAT:
        return "Снятие после старта доступно только в круговом турнире."
    if tournament.status in (TournamentStatus.CANCELLED, TournamentStatus.COMPLETED):
        return "Турнир уже завершён или отменён."
    if not getattr(tournament, "bracket_generated", False):
        return "Турнир ещё не начался — используйте отмену записи."
    if tournament.is_doubles():
        team = get_player_team(tournament, player)
        if team is None:
            return "Ваша пара не найдена в турнире."
        if TournamentWithdrawal.objects.filter(
            tournament=tournament, team=team
        ).exists():
            return "Вы уже сняты с турнира."
    elif TournamentWithdrawal.objects.filter(
        tournament=tournament, player=player
    ).exists():
        return "Вы уже сняты с турнира."
    return None


def _refund_coverage(
    tournament: Tournament, user: User, coverage: TournamentRegistrationCoverage
) -> tuple[bool, bool, bool]:
    """Вернуть оплату за слот подписки или лимит клубного тарифа.

    Args:
        tournament: Турнир.
        user: Пользователь участника.
        coverage: Запись о покрытии регистрации.

    Returns:
        tuple[bool, bool, bool]: Вернули ли FT, восстановили ли лимит клуба
        и можно ли удалять запись о покрытии.
    """
    refunded_ft = False
    restored_limit = False
    delete_coverage = True
    if coverage.coverage_type == (
        TournamentRegistrationCoverage.CoverageType.SUBSCRIPTION_SLOT
    ):
        subscription = getattr(user, "subscription", None)
        if subscription is not None:
            subscription.refund_fancoin(
                TOURNAMENT_REGISTRATION_COST,
                reason=FancoinTransaction.Reason.TOURNAMENT_CANCEL,
                tournament=tournament,
            )
            refunded_ft = True
    elif coverage.coverage_type == (
        TournamentRegistrationCoverage.CoverageType.CLUB_PLAN_SLOT
    ):
        member = _active_club_member(tournament, user)
        if member is not None:
            from apps.clubs.plan_services import restore_member_tournament_limit

            restored_limit = restore_member_tournament_limit(member)
            # Если слот вернуть не удалось, оставляем покрытие: игрок уже оплатил
            # регистрацию и сможет воспользоваться ею при повторной записи.
            delete_coverage = restored_limit
    return refunded_ft, restored_limit, delete_coverage


def _active_club_member(tournament: Tournament, user: User) -> ClubMember | None:
    """Найти активного участника клуба, к которому относится турнир."""
    if not tournament.club_id:
        return None
    from apps.clubs.models import ClubMember, ClubMemberStatus

    member: ClubMember | None = ClubMember.objects.filter(
        club_id=tournament.club_id,
        user=user,
        status=ClubMemberStatus.ACTIVE,
    ).first()
    return member


def get_registration_refund_preview(
    tournament: Tournament, player: Player
) -> RegistrationRefundPreview:
    """Рассчитать возвраты, которые игрок получит при отмене записи.

    Предпросмотр используется только для подтверждения в интерфейсе.
    Итоговые суммы определяет :func:`cancel_player_registration` в момент
    отмены, поэтому расхождение из-за изменившегося состояния безопасно.

    Args:
        tournament: Турнир.
        player: Игрок.

    Returns:
        RegistrationRefundPreview: Ожидаемые возвраты и отмены платежей.
    """
    user = player.user
    fancoin = 0
    restores_club_limit = False
    coverage = tournament.registration_coverages.filter(user=user).first()
    if coverage is not None:
        if (
            coverage.coverage_type
            == (TournamentRegistrationCoverage.CoverageType.SUBSCRIPTION_SLOT)
            and getattr(user, "subscription", None) is not None
        ):
            fancoin = TOURNAMENT_REGISTRATION_COST
        elif coverage.coverage_type == (
            TournamentRegistrationCoverage.CoverageType.CLUB_PLAN_SLOT
        ):
            restores_club_limit = _active_club_member(tournament, user) is not None

    expected_onsite = tournament.onsite_payments.filter(
        user=user, status=TournamentOnsitePayment.Status.EXPECTED
    ).exists()
    received_onsite = (
        tournament.onsite_payments.filter(
            user=user, status=TournamentOnsitePayment.Status.RECEIVED
        )
        .order_by("-pk")
        .first()
    )
    pending_invoice = tournament.postpayment_invoices.filter(
        user=user, status=TournamentPostpaymentInvoice.Status.PENDING
    ).exists()

    online_amount = get_online_entry_payment_amount(tournament, user)
    member = _active_club_member(tournament, user)
    balance_refund: Decimal | None = None
    manual_refund: Decimal | None = None
    if online_amount is not None and online_amount > 0:
        if member is not None:
            balance_refund = online_amount
        else:
            manual_refund = online_amount
    if received_onsite is not None:
        manual_refund = (manual_refund or Decimal("0")) + received_onsite.amount

    return RegistrationRefundPreview(
        fancoin=fancoin,
        restores_club_limit=restores_club_limit,
        balance_refund=balance_refund,
        manual_refund=manual_refund,
        cancels_expected_payment=expected_onsite,
        cancels_postpayment_invoice=pending_invoice,
    )


def _remove_registration(tournament: Tournament, player: Player) -> bool:
    """Удалить игрока из одиночного турнира или аккуратно распустить пару."""
    if tournament.is_doubles():
        team = (
            TournamentTeam.objects.select_for_update()
            .filter(tournament=tournament, player1=player)
            .first()
            or TournamentTeam.objects.select_for_update()
            .filter(tournament=tournament, player2=player)
            .first()
        )
        if team is None:
            return False
        if team.player1_id == player.pk:
            if team.player2_id is not None:
                # Партнёр остаётся в турнире как первый игрок пары.
                team.player1 = team.player2
                team.player2 = None
                team.save(update_fields=["player1", "player2"])
            else:
                team.delete()
        else:
            team.player2 = None
            team.save(update_fields=["player2"])
        return True
    if not tournament.participants.filter(pk=player.pk).exists():
        return False
    tournament.participants.remove(player)
    return True


@transaction.atomic
def cancel_player_registration(
    tournament: Tournament, player: Player
) -> RegistrationCancelResult:
    """Отменить запись игрока до старта с возвратами и закрытием оплат.

    Args:
        tournament: Турнир.
        player: Игрок, отменяющий запись.

    Returns:
        RegistrationCancelResult: Итог операции и данные для сообщения.
    """
    tournament = cast(
        Tournament, Tournament.objects.select_for_update().get(pk=tournament.pk)
    )
    block_reason = get_cancel_block_reason(tournament, player)
    if block_reason:
        return RegistrationCancelResult(ok=False, message=block_reason)

    user = player.user
    if not _remove_registration(tournament, player):
        return RegistrationCancelResult(
            ok=False, message="Запись на турнир не найдена."
        )

    refunded_ft = False
    restored_limit = False
    coverage = (
        tournament.registration_coverages.select_for_update().filter(user=user).first()
    )
    if coverage is not None:
        refunded_ft, restored_limit, delete_coverage = _refund_coverage(
            tournament, user, coverage
        )
        if delete_coverage:
            coverage.delete()

    close_expected_onsite_payments(tournament, user=user, reason="registration_removed")
    cancel_pending_entry_invoice(tournament, user)

    refunded_to_balance = False
    refund_request_created = False
    # Взнос, реально полученный на корте, всегда возвращается вручную.
    refund_request_created = create_onsite_refund_request(tournament, user) is not None
    online_amount = get_online_entry_payment_amount(tournament, user)
    member = _active_club_member(tournament, user)
    if online_amount is not None and online_amount > 0 and member is not None:
        from apps.clubs.finance_services import credit_member_balance
        from apps.clubs.models import ClubMemberBalanceTransaction

        credit_member_balance(
            member,
            online_amount,
            source=ClubMemberBalanceTransaction.Source.TOURNAMENT_REFUND,
            description=f"Возврат за отмену турнира «{tournament.name}»",
            reference=f"tournament:{tournament.id}",
            metadata={"tournament_id": tournament.id},
        )
        refunded_to_balance = True
    elif online_amount is not None and online_amount > 0:
        refund_request_created = (
            create_entry_refund_request(tournament, user) is not None
        ) or refund_request_created

    parts = ["Запись на турнир отменена."]
    if refunded_to_balance:
        parts.append("Оплаченная сумма возвращена на баланс клуба.")
    if refunded_ft:
        parts.append("FANcoin за регистрацию возвращены на баланс.")
    if restored_limit:
        parts.append("Лимит регистраций по тарифу восстановлен.")
    if refund_request_created:
        parts.append("Для возврата взноса создана заявка — обратитесь к организатору.")
    return RegistrationCancelResult(
        ok=True,
        message=" ".join(parts),
        refunded_ft=refunded_ft,
        restored_limit=restored_limit,
        refunded_to_balance=refunded_to_balance,
        refund_request_created=refund_request_created,
    )


def withdraw_player_from_tournament(
    tournament: Tournament,
    player: Player,
    *,
    withdrawn_by: AbstractBaseUser | None = None,
) -> RegistrationCancelResult:
    """Снять игрока с кругового турнира после старта.

    Args:
        tournament: Турнир.
        player: Игрок.
        withdrawn_by: Пользователь, инициировавший снятие.

    Returns:
        RegistrationCancelResult: Итог операции и текст для сообщения.
    """
    block_reason = get_withdraw_block_reason(tournament, player)
    if block_reason:
        return RegistrationCancelResult(ok=False, message=block_reason)

    from .withdraw import withdraw_participant

    if tournament.is_doubles():
        team = get_player_team(tournament, player)
        ok, message = withdraw_participant(
            tournament, team=team, withdrawn_by=withdrawn_by
        )
    else:
        ok, message = withdraw_participant(
            tournament, player=player, withdrawn_by=withdrawn_by
        )
    return RegistrationCancelResult(ok=ok, message=message)
