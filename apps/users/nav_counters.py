"""Счётчики активных событий игрока для панели навигации."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Count, Q

from apps.camps.models import CampApplication
from apps.clubs.models import ClubMember, ClubMemberStatus
from apps.sparring.models import (
    DoublesJoinRequest,
    DoublesJoinRequestStatus,
    DoublesMatchRequest,
    DoublesMatchRequestStatus,
    SparringInvitation,
    SparringRequest,
    SparringResponse,
)
from apps.tournaments.models import (
    Match,
    Tournament,
    TournamentStatus,
    TournamentWithdrawal,
)
from apps.tournaments.registration_cancel import LIVE_STATUSES
from apps.tournaments.utils import match_participant_filter
from apps.training.models import TrainingEnrollment

if TYPE_CHECKING:
    from apps.users.models import Player, User

ACTIVE_TOURNAMENT_STATUSES = (
    TournamentStatus.UPCOMING,
    *LIVE_STATUSES,
)

ACTIVE_DOUBLES_REQUEST_STATUSES = (
    DoublesMatchRequestStatus.OPEN,
    DoublesMatchRequestStatus.FORMING,
    DoublesMatchRequestStatus.READY,
)

ACTIVE_MATCH_STATUSES = (
    Match.MatchStatus.SCHEDULED,
    Match.MatchStatus.IN_PROGRESS,
)

FINISHED_TOURNAMENT_STATUSES = (
    TournamentStatus.COMPLETED,
    TournamentStatus.CANCELLED,
)

ACTIVE_TRAINING_STATUSES = (
    TrainingEnrollment.Status.PENDING,
    TrainingEnrollment.Status.CONTACTED,
    TrainingEnrollment.Status.CONFIRMED,
)

ACTIVE_CAMP_STATUSES = (
    CampApplication.Status.NEW,
    CampApplication.Status.CONTACTED,
    CampApplication.Status.AGREED,
    CampApplication.Status.CONFIRMED,
    CampApplication.Status.WAITLIST,
)


@dataclass(frozen=True, slots=True)
class NavEventCounters:
    """Разбивка активных событий и непрочитанных уведомлений пользователя."""

    tournaments: int = 0
    sparrings: int = 0
    matches: int = 0
    sparring_matches: int = 0
    trainings: int = 0
    camps: int = 0
    club_invitations: int = 0
    notifications: int = 0

    @property
    def applications(self) -> int:
        """Общее число активных заявок (турниры + спарринги)."""
        return self.tournaments + self.sparrings

    @property
    def all_matches(self) -> int:
        """Общее число активных матчей (турнирные + спарринговые)."""
        return self.matches + self.sparring_matches

    @property
    def total(self) -> int:
        """Суммарное число активных событий и непрочитанных уведомлений."""
        return (
            self.applications
            + self.all_matches
            + self.trainings
            + self.camps
            + self.club_invitations
            + self.notifications
        )


def count_active_tournaments(player: Player) -> int:
    """Посчитать активные турнирные регистрации игрока (как в «Моих заявках»).

    Учитываются предстоящие и идущие турниры, из которых игрок (или его пара)
    не снялся.

    Args:
        player: Профиль игрока.

    Returns:
        int: Количество активных турниров игрока.
    """
    tournament_ids = list(
        Tournament.objects.filter(
            Q(participants=player)
            | Q(teams__player1=player)
            | Q(teams__player2=player),
            status__in=ACTIVE_TOURNAMENT_STATUSES,
        )
        .values_list("pk", flat=True)
        .distinct()
    )
    if not tournament_ids:
        return 0

    withdrawn_ids = set(
        TournamentWithdrawal.objects.filter(tournament_id__in=tournament_ids)
        .filter(Q(player=player) | Q(team__player1=player) | Q(team__player2=player))
        .values_list("tournament_id", flat=True)
        .distinct()
    )
    return len(set(tournament_ids) - withdrawn_ids)


def count_active_sparrings(player: Player) -> int:
    """Посчитать активные спарринговые заявки, отклики и приглашения игрока.

    Логика полностью совпадает с подсчётом ``sparring_active_count`` на
    странице «Мои заявки».

    Args:
        player: Профиль игрока.

    Returns:
        int: Количество активных спарринговых записей.
    """
    singles_count = SparringRequest.objects.filter(
        player=player,
        status=SparringRequest.Status.ACTIVE,
    ).count()
    doubles_count = (
        DoublesMatchRequest.objects.filter(
            Q(created_by=player) | Q(teams__members__player=player),
            status__in=ACTIVE_DOUBLES_REQUEST_STATUSES,
        )
        .distinct()
        .count()
    )
    responses_count = SparringResponse.objects.filter(
        respondent=player,
        status=SparringResponse.ResponseStatus.PENDING,
    ).count()
    joins_count = DoublesJoinRequest.objects.filter(
        created_by=player,
        status=DoublesJoinRequestStatus.PENDING,
    ).count()
    received_invites_count = SparringInvitation.objects.filter(
        invitee=player,
        status=SparringInvitation.Status.PENDING,
    ).count()
    sent_invites_count = SparringInvitation.objects.filter(
        inviter=player,
        status=SparringInvitation.Status.PENDING,
    ).count()
    return int(
        singles_count
        + doubles_count
        + responses_count
        + joins_count
        + received_invites_count
        + sent_invites_count
    )


def count_active_matches(player: Player) -> tuple[int, int]:
    """Посчитать активные (незавершённые) турнирные матчи и личные встречи.

    Категории не пересекаются:
    - турнирные матчи платформы (``MatchType.TOURNAMENT``, ``club__isnull=True``,
      турнир не завершён и не отменён) относятся к «Моим матчам»;
    - спарринговые матчи (``MatchType.SPARRING``) относятся к «Личным встречам».

    Args:
        player: Профиль игрока.

    Returns:
        tuple[int, int]: Пара ``(tournament_matches, sparring_matches)``.
    """
    from apps.tournaments.retroactive import exclude_draft_retroactive_matches

    agg = exclude_draft_retroactive_matches(
        Match.objects.filter(
            match_participant_filter(player),
            status__in=ACTIVE_MATCH_STATUSES,
        )
    ).aggregate(
        tournament_matches=Count(
            "id",
            distinct=True,
            filter=Q(
                match_type=Match.MatchType.TOURNAMENT,
                tournament__isnull=False,
                tournament__club__isnull=True,
            )
            & ~Q(tournament__status__in=FINISHED_TOURNAMENT_STATUSES),
        ),
        sparring_matches=Count(
            "id",
            distinct=True,
            filter=Q(match_type=Match.MatchType.SPARRING),
        ),
    )
    return (
        int(agg["tournament_matches"] or 0),
        int(agg["sparring_matches"] or 0),
    )


def _get_player_or_none(user: User) -> Player | None:
    """Безопасно получить профиль игрока без лишнего исключения."""
    try:
        return user.player
    except ObjectDoesNotExist:
        return None


def get_nav_event_counters(
    user: Any,
    *,
    unread_notifications_count: int = 0,
) -> NavEventCounters:
    """Собрать все счётчики активных событий для авторизованного пользователя.

    Args:
        user: Пользователь из запроса.
        unread_notifications_count: Число непрочитанных уведомлений в ЛК.

    Returns:
        NavEventCounters: Объект со счётчиками по разделам и общей суммой.
    """
    if not user or not getattr(user, "is_authenticated", False):
        return NavEventCounters()

    player = _get_player_or_none(user)
    tournaments = 0
    sparrings = 0
    matches = 0
    sparring_matches = 0
    trainings = 0

    if player is not None:
        tournaments = count_active_tournaments(player)
        sparrings = count_active_sparrings(player)
        matches, sparring_matches = count_active_matches(player)
        trainings = TrainingEnrollment.objects.filter(
            player=player,
            status__in=ACTIVE_TRAINING_STATUSES,
        ).count()

    camps = CampApplication.objects.filter(
        user=user,
        status__in=ACTIVE_CAMP_STATUSES,
    ).count()
    club_invitations = ClubMember.objects.filter(
        user=user,
        status=ClubMemberStatus.INVITED,
    ).count()

    return NavEventCounters(
        tournaments=tournaments,
        sparrings=sparrings,
        matches=matches,
        sparring_matches=sparring_matches,
        trainings=trainings,
        camps=camps,
        club_invitations=club_invitations,
        notifications=max(0, int(unread_notifications_count)),
    )
