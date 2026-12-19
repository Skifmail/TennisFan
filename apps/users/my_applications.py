"""Личный кабинет: «Мои заявки» — турниры и спарринги в одном месте."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Protocol, TypeVar, cast

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import models
from django.db.models import Prefetch
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.sparring.models import (
    DoublesJoinRequest,
    DoublesJoinRequestStatus,
    DoublesMatchRequest,
    DoublesMatchRequestStatus,
    SparringInvitation,
    SparringRequest,
    SparringResponse,
)
from apps.sparring.utils import user_has_sparring_access
from apps.tournaments.entry_payment import get_paid_entry_user_ids
from apps.tournaments.models import (
    Tournament,
    TournamentOnsitePayment,
    TournamentPostpaymentInvoice,
    TournamentRegistrationCoverage,
    TournamentStatus,
    TournamentTeam,
    TournamentWithdrawal,
)
from apps.tournaments.registration_cancel import (
    LIVE_STATUSES,
    RegistrationRefundPreview,
    cancel_player_registration,
    get_cancel_block_reason,
    get_registration_refund_preview,
    get_withdraw_block_reason,
    withdraw_player_from_tournament,
)

if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser

    from apps.users.models import Player


class _HasStatus(Protocol):
    """Объект с текстовым статусом заявки."""

    status: str


_StatusItem = TypeVar("_StatusItem", bound=_HasStatus)


@dataclass(frozen=True, slots=True)
class TournamentApplication:
    """Строка регистрации игрока на турнир для шаблона.

    Attributes:
        tournament: Турнир.
        team: Пара игрока в парном турнире.
        partner: Напарник, если он уже выбран.
        is_withdrawn: Игрок или его пара сняты с турнира.
        status_label: Подпись состояния регистрации.
        status_tone: CSS-модификатор состояния.
        payment_label: Подпись состояния взноса.
        can_cancel: Можно ли отменить запись.
        cancel_block_reason: Почему отмена недоступна.
        cancel_details: Подробности возвратов для окна подтверждения.
        cancel_refund_summary: Короткая строка возвратов для карточки.
        can_withdraw: Можно ли сняться после старта.
        withdraw_block_reason: Почему снятие недоступно.
    """

    tournament: Tournament
    team: TournamentTeam | None
    partner: Player | None
    is_withdrawn: bool
    status_label: str
    status_tone: str
    payment_label: str
    can_cancel: bool
    cancel_block_reason: str
    cancel_details: str
    cancel_refund_summary: str
    can_withdraw: bool
    withdraw_block_reason: str
    postpayment_payment_url: str = ""
    can_switch_to_onsite: bool = False
    onsite_switch_url: str = ""


_POSTPAYMENT_STATUS_LABELS: dict[str, str] = {
    "pending": "ожидает оплаты",
    "paid": "оплачена",
    "expired": "просрочена",
    "cancelled": "отменена",
}


def _payment_label(
    tournament: Tournament,
    coverage: TournamentRegistrationCoverage | None,
    onsite: TournamentOnsitePayment | None,
    invoice: TournamentPostpaymentInvoice | None,
    has_entry_payment: bool,
) -> str:
    """Собрать понятную подпись о взносе без лишних запросов к БД."""
    if coverage is not None:
        return f"Покрыто: {coverage.get_coverage_type_display().lower()}"
    if onsite is not None:
        return onsite.get_status_display()
    if invoice is not None:
        status_label = _POSTPAYMENT_STATUS_LABELS.get(invoice.status, invoice.status)
        return f"Постоплата: {status_label}"
    if has_entry_payment:
        return "Взнос оплачен"
    if tournament.entry_fee and tournament.entry_fee > 0:
        return "Взнос не отмечен"
    return "Без взноса"


def _status_for(tournament: Tournament, is_withdrawn: bool) -> tuple[str, str]:
    """Вернуть подпись и тон статуса регистрации."""
    if is_withdrawn:
        return "Вы снялись", "muted"
    if tournament.status == TournamentStatus.CANCELLED:
        return "Турнир отменён", "danger"
    if tournament.status == TournamentStatus.COMPLETED:
        return "Завершён", "muted"
    if tournament.status in LIVE_STATUSES:
        return "Идёт", "live"
    return "Зарегистрирован", "success"


def _partner_for(team: TournamentTeam | None, player: Player) -> Player | None:
    """Вернуть напарника, если пара уже укомплектована."""
    if team is None:
        return None
    if team.player1_id == player.pk:
        return cast("Player | None", team.player2)
    return cast("Player", team.player1)


def _format_money(amount: Decimal) -> str:
    """Показать сумму без лишних нулей и с пробелами между разрядами."""
    if amount == amount.to_integral_value():
        return f"{int(amount):,}".replace(",", " ")
    return f"{amount:,.2f}".replace(",", " ").replace(".", ",")


def _cancel_details(preview: RegistrationRefundPreview) -> str:
    """Собрать текст подтверждения с конкретными возвратами."""
    parts: list[str] = []
    if preview.fancoin:
        parts.append(f"На ваш счёт вернётся {preview.fancoin} FANcoin (FT).")
    if preview.restores_club_limit:
        parts.append("Лимит регистраций по клубному тарифу восстановится.")
    if preview.balance_refund:
        parts.append(
            f"Взнос {_format_money(preview.balance_refund)} ₽ вернётся "
            "на баланс клуба."
        )
    if preview.manual_refund:
        parts.append(
            f"Для возврата взноса {_format_money(preview.manual_refund)} ₽ "
            "будет создана заявка организатору."
        )
    if preview.cancels_expected_payment:
        parts.append("Ожидаемый взнос на корте будет отменён.")
    if preview.cancels_postpayment_invoice:
        parts.append("Неоплаченный счёт постоплаты будет отменён.")
    if not parts:
        return "Возвратов не будет. Запись будет удалена из турнира."
    return " ".join(parts)


def _cancel_refund_summary(preview: RegistrationRefundPreview) -> str:
    """Собрать короткую подпись о возвратах для карточки заявки."""
    parts: list[str] = []
    if preview.fancoin:
        parts.append(f"{preview.fancoin} FANcoin")
    if preview.balance_refund:
        parts.append(f"{_format_money(preview.balance_refund)} ₽ на баланс клуба")
    if preview.manual_refund:
        parts.append(f"{_format_money(preview.manual_refund)} ₽ — заявка на возврат")
    if preview.restores_club_limit:
        parts.append("лимит тарифа")
    if parts:
        return "При отмене: " + ", ".join(parts)
    if preview.cancels_expected_payment or preview.cancels_postpayment_invoice:
        return "При отмене: платёж будет отменён, возвратов нет"
    return "При отмене: без возвратов"


def build_tournament_applications(player: Player) -> list[TournamentApplication]:
    """Собрать все регистрации игрока, включая турниры без матчей.

    Args:
        player: Игрок.

    Returns:
        list[TournamentApplication]: Строки, отсортированные по смыслу.
    """
    user = player.user
    tournaments = list(
        Tournament.objects.filter(
            models.Q(participants=player)
            | models.Q(teams__player1=player)
            | models.Q(teams__player2=player)
        )
        .select_related("club", "court")
        .prefetch_related(
            Prefetch(
                "teams",
                queryset=TournamentTeam.objects.filter(
                    models.Q(player1=player) | models.Q(player2=player)
                ).select_related("player1__user", "player2__user"),
                to_attr="player_teams",
            )
        )
        .distinct()
    )
    tournament_ids = [item.pk for item in tournaments]
    if not tournament_ids:
        return []

    coverages = {
        item.tournament.pk: item
        for item in TournamentRegistrationCoverage.objects.filter(
            user=user, tournament_id__in=tournament_ids
        ).select_related("tournament")
    }
    onsite_payments = {
        item.tournament_id: item
        for item in TournamentOnsitePayment.objects.filter(
            user=user,
            tournament_id__in=tournament_ids,
            status__in=(
                TournamentOnsitePayment.Status.EXPECTED,
                TournamentOnsitePayment.Status.RECEIVED,
            ),
        ).order_by("pk")
    }
    invoices = {
        item.tournament_id: item
        for item in TournamentPostpaymentInvoice.objects.filter(
            user=user,
            tournament_id__in=tournament_ids,
            status__in=(
                TournamentPostpaymentInvoice.Status.PENDING,
                TournamentPostpaymentInvoice.Status.PAID,
            ),
        ).order_by("pk")
    }
    team_ids = [
        team.pk for item in tournaments for team in getattr(item, "player_teams", [])
    ]
    withdrawals = list(
        TournamentWithdrawal.objects.filter(tournament_id__in=tournament_ids)
        .filter(models.Q(player=player) | models.Q(team_id__in=team_ids))
        .select_related("tournament", "player", "team")
    )
    withdrawn_tournament_ids = {
        item.tournament.pk for item in withdrawals if item.player == player
    }
    withdrawn_team_ids = {item.team.pk for item in withdrawals if item.team is not None}

    rows: list[TournamentApplication] = []
    for tournament in tournaments:
        teams = getattr(tournament, "player_teams", [])
        team = teams[0] if teams else None
        is_withdrawn = tournament.pk in withdrawn_tournament_ids or (
            team is not None and team.pk in withdrawn_team_ids
        )
        status_label, status_tone = _status_for(tournament, is_withdrawn)
        cancel_block = get_cancel_block_reason(tournament, player)
        withdraw_block = get_withdraw_block_reason(tournament, player)
        can_cancel = cancel_block is None
        preview = (
            get_registration_refund_preview(tournament, player) if can_cancel else None
        )
        coverage = coverages.get(tournament.pk)
        onsite = onsite_payments.get(tournament.pk)
        invoice = invoices.get(tournament.pk)
        has_entry_paid = user.pk in get_paid_entry_user_ids(tournament)
        postpayment_payment_url = ""
        can_switch_to_onsite = False
        onsite_switch_url = ""
        if (
            not is_withdrawn
            and tournament.allow_postpayment
            and not tournament.bracket_generated
            and tournament.status
            not in (TournamentStatus.CANCELLED, TournamentStatus.COMPLETED)
            and coverage is None
            and onsite is None
            and not has_entry_paid
        ):
            if (
                invoice is not None
                and invoice.status == TournamentPostpaymentInvoice.Status.PENDING
                and tournament.postpayment_window_started_at is not None
            ):
                postpayment_payment_url = (
                    f"{reverse('payment_preview')}"
                    f"?type=tournament&id={tournament.pk}&invoice={invoice.pk}"
                )
            if tournament.allow_onsite_payment and (
                (
                    invoice is not None
                    and invoice.status == TournamentPostpaymentInvoice.Status.PENDING
                )
                or tournament.postpayment_window_started_at is None
            ):
                can_switch_to_onsite = True
                onsite_switch_url = reverse(
                    "tournament_postpayment_onsite",
                    kwargs={"slug": tournament.slug},
                )
                if invoice is not None:
                    onsite_switch_url = f"{onsite_switch_url}?invoice={invoice.pk}"
        rows.append(
            TournamentApplication(
                tournament=tournament,
                team=team,
                partner=_partner_for(team, player),
                is_withdrawn=is_withdrawn,
                status_label=status_label,
                status_tone=status_tone,
                payment_label=_payment_label(
                    tournament,
                    coverage,
                    onsite,
                    invoice,
                    has_entry_paid,
                ),
                can_cancel=can_cancel,
                cancel_block_reason=cancel_block or "",
                cancel_details=_cancel_details(preview) if preview else "",
                cancel_refund_summary=(
                    _cancel_refund_summary(preview) if preview else ""
                ),
                can_withdraw=withdraw_block is None,
                withdraw_block_reason=withdraw_block or "",
                postpayment_payment_url=postpayment_payment_url,
                can_switch_to_onsite=can_switch_to_onsite,
                onsite_switch_url=onsite_switch_url,
            )
        )

    def _start_key(item: TournamentApplication) -> date:
        return item.tournament.start_date or date.max

    upcoming: list[TournamentApplication] = []
    live: list[TournamentApplication] = []
    finished: list[TournamentApplication] = []
    for item in rows:
        if item.is_withdrawn or item.tournament.status not in (
            TournamentStatus.UPCOMING,
            *LIVE_STATUSES,
        ):
            finished.append(item)
        elif item.tournament.status == TournamentStatus.UPCOMING:
            upcoming.append(item)
        else:
            live.append(item)
    upcoming.sort(key=_start_key)
    live.sort(key=_start_key)
    finished.sort(key=_start_key, reverse=True)
    return [*upcoming, *live, *finished]


def _split_by_status(
    items: list[_StatusItem], active_statuses: tuple[object, ...]
) -> tuple[list[_StatusItem], list[_StatusItem]]:
    """Разделить заявки на активные и историю, сохранив порядок."""
    active = [item for item in items if item.status in active_statuses]
    history = [item for item in items if item.status not in active_statuses]
    return active, history


def build_sparring_context(player: Player) -> dict[str, object]:
    """Собрать заявки, отклики и приглашения игрока по спаррингам.

    Args:
        player: Игрок.

    Returns:
        dict[str, object]: Набор списков и счётчиков для шаблона.
    """
    singles = list(
        SparringRequest.objects.filter(player=player)
        .prefetch_related("responses__respondent__user")
        .order_by("-created_at")
    )
    doubles = list(
        DoublesMatchRequest.objects.filter(
            models.Q(created_by=player) | models.Q(teams__members__player=player)
        )
        .select_related("match")
        .prefetch_related(
            "teams__members__player__user",
            "join_requests__members__player__user",
        )
        .distinct()
        .order_by("-created_at")
    )
    my_responses = list(
        SparringResponse.objects.filter(respondent=player)
        .select_related(
            "sparring_request__player",
            "sparring_request__player__user",
            "match",
        )
        .order_by("-created_at")
    )
    my_join_requests = list(
        DoublesJoinRequest.objects.filter(created_by=player)
        .select_related("match_request__created_by", "match_request__match")
        .order_by("-created_at")
    )
    received_invitations = list(
        SparringInvitation.objects.filter(invitee=player)
        .select_related("inviter__user", "match")
        .order_by("-created_at")
    )
    sent_invitations = list(
        SparringInvitation.objects.filter(inviter=player)
        .select_related("invitee__user", "match")
        .order_by("-created_at")
    )

    singles_active, singles_history = _split_by_status(
        singles, (SparringRequest.Status.ACTIVE,)
    )
    doubles_active, doubles_history = _split_by_status(
        doubles,
        (
            DoublesMatchRequestStatus.OPEN,
            DoublesMatchRequestStatus.FORMING,
            DoublesMatchRequestStatus.READY,
        ),
    )
    responses_active, responses_history = _split_by_status(
        my_responses, (SparringResponse.ResponseStatus.PENDING,)
    )
    joins_active, joins_history = _split_by_status(
        my_join_requests, (DoublesJoinRequestStatus.PENDING,)
    )
    received_active, received_history = _split_by_status(
        received_invitations, (SparringInvitation.Status.PENDING,)
    )
    sent_active, sent_history = _split_by_status(
        sent_invitations, (SparringInvitation.Status.PENDING,)
    )

    active_count = sum(
        len(items)
        for items in (
            singles_active,
            doubles_active,
            responses_active,
            joins_active,
            received_active,
            sent_active,
        )
    )
    return {
        "has_sparring_access": user_has_sparring_access(player.user),
        "singles_active": singles_active,
        "singles_history": singles_history,
        "doubles_active": doubles_active,
        "doubles_history": doubles_history,
        "responses_active": responses_active,
        "responses_history": responses_history,
        "joins_active": joins_active,
        "joins_history": joins_history,
        "received_active": received_active,
        "received_history": received_history,
        "sent_active": sent_active,
        "sent_history": sent_history,
        "sparring_active_count": active_count,
    }


@login_required
def my_applications(request: HttpRequest) -> HttpResponse:
    """Показать централизованный список заявок игрока.

    Args:
        request: Запрос авторизованного пользователя.

    Returns:
        HttpResponse: Страница с вкладками турниров и спаррингов.
    """
    player = getattr(request.user, "player", None)
    if player is None:
        messages.error(request, "Заполните профиль игрока.")
        return redirect("profile_edit")

    tab = (request.GET.get("tab") or "tournaments").strip()
    if tab not in ("tournaments", "sparring"):
        tab = "tournaments"

    tournament_rows = build_tournament_applications(player)
    sparring = build_sparring_context(player)
    tournament_active_count = sum(
        1
        for row in tournament_rows
        if not row.is_withdrawn
        and row.tournament.status in (TournamentStatus.UPCOMING, *LIVE_STATUSES)
    )

    return render(
        request,
        "users/my_applications.html",
        {
            "tab": tab,
            "tournament_rows": tournament_rows,
            "tournament_active_count": tournament_active_count,
            **sparring,
        },
    )


@login_required
@require_POST
def my_application_cancel_tournament(request: HttpRequest, slug: str) -> HttpResponse:
    """Отменить запись текущего игрока на турнир.

    Args:
        request: POST-запрос авторизованного пользователя.
        slug: Slug турнира.

    Returns:
        HttpResponse: Редирект обратно во вкладку турниров.
    """
    player = getattr(request.user, "player", None)
    if player is None:
        messages.error(request, "Заполните профиль игрока.")
        return redirect("profile_edit")

    tournament = get_object_or_404(Tournament, slug=slug)
    result = cancel_player_registration(tournament, player)
    if result.ok:
        messages.success(request, result.message)
    else:
        messages.error(request, result.message)
    return redirect(f"{reverse('my_applications')}?tab=tournaments")


@login_required
@require_POST
def my_application_withdraw_tournament(request: HttpRequest, slug: str) -> HttpResponse:
    """Снять текущего игрока с кругового турнира после старта.

    Args:
        request: POST-запрос авторизованного пользователя.
        slug: Slug турнира.

    Returns:
        HttpResponse: Редирект обратно во вкладку турниров.
    """
    player = getattr(request.user, "player", None)
    if player is None:
        messages.error(request, "Заполните профиль игрока.")
        return redirect("profile_edit")

    tournament = get_object_or_404(Tournament, slug=slug)
    result = withdraw_player_from_tournament(
        tournament,
        player,
        withdrawn_by=cast("AbstractBaseUser", request.user),
    )
    if result.ok:
        messages.success(request, result.message)
    else:
        messages.error(request, result.message)
    return redirect(f"{reverse('my_applications')}?tab=tournaments")
