"""Форма игроков: исходы последних матчей для карточек рейтинга."""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from django.db.models import F, Q

from apps.core.sports import SportArg, sport_code

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from apps.tournaments.models import Match

RECENT_FORM_LENGTH: Final[int] = 5
# Порция чтения: обычно хватает одной, чтобы собрать форму всей страницы.
_MATCH_CHUNK_SIZE: Final[int] = 200


class MatchOutcome(StrEnum):
    """Исход матча с точки зрения одного игрока."""

    WIN = "win"
    LOSS = "loss"
    DRAW = "draw"

    @property
    def label(self) -> str:
        """Полное название исхода для подсказок и скринридеров."""
        return _OUTCOME_LABELS[self]

    @property
    def letter(self) -> str:
        """Однобуквенное обозначение исхода: «победа» и «поражение» начинаются
        одинаково, поэтому победа обозначается «В» (выигрыш)."""
        return _OUTCOME_LETTERS[self]


_OUTCOME_LABELS: Final[dict[MatchOutcome, str]] = {
    MatchOutcome.WIN: "победа",
    MatchOutcome.LOSS: "поражение",
    MatchOutcome.DRAW: "ничья",
}
_OUTCOME_LETTERS: Final[dict[MatchOutcome, str]] = {
    MatchOutcome.WIN: "В",
    MatchOutcome.LOSS: "П",
    MatchOutcome.DRAW: "Н",
}


def _counted_matches(player_ids: list[int], sport: SportArg) -> QuerySet[Match]:
    """Завершённые матчи игроков, которые могут входить в статистику.

    Технические проходы («Свободный круг») и дружеские спарринги не меняют
    счётчики побед, поэтому в форму тоже не попадают.

    Args:
        player_ids: Идентификаторы игроков.
        sport: Код вида спорта.

    Returns:
        QuerySet[Match]: Матчи от новых к старым.
    """
    from apps.tournaments.models import Match
    from apps.tournaments.retroactive import exclude_draft_retroactive_matches

    return (
        exclude_draft_retroactive_matches(
            Match.objects.filter(
                Q(player1_id__in=player_ids)
                | Q(player2_id__in=player_ids)
                | Q(partner1_id__in=player_ids)
                | Q(partner2_id__in=player_ids)
                | Q(team1__player1_id__in=player_ids)
                | Q(team1__player2_id__in=player_ids)
                | Q(team2__player1_id__in=player_ids)
                | Q(team2__player2_id__in=player_ids),
                sport=sport_code(sport),
                status__in=(Match.MatchStatus.COMPLETED, Match.MatchStatus.WALKOVER),
            )
        )
        .exclude(
            Q(player1__is_bye=True)
            | Q(player2__is_bye=True)
            | Q(team1__player1__is_bye=True)
            | Q(team2__player1__is_bye=True)
        )
        .exclude(sparring_team_request__is_friendly=True)
        .exclude(sparring_response__sparring_request__is_friendly=True)
        .exclude(sparring_invitation_records__is_friendly=True)
        .exclude(doubles_match_request__is_friendly=True)
        .select_related("team1", "team2")
        .order_by(
            F("completed_datetime").desc(nulls_last=True),
            F("scheduled_datetime").desc(nulls_last=True),
            "-pk",
        )
    )


def _side_player_ids(match: Match) -> tuple[set[int], set[int]]:
    """Вернуть идентификаторы игроков первой и второй стороны матча."""
    if match.team1 is not None and match.team2 is not None:
        side1 = (match.team1.player1_id, match.team1.player2_id)
        side2 = (match.team2.player1_id, match.team2.player2_id)
    else:
        side1 = (match.player1_id, match.partner1_id)
        side2 = (match.player2_id, match.partner2_id)
    return (
        {pk for pk in side1 if pk is not None},
        {pk for pk in side2 if pk is not None},
    )


def _is_outside_statistics(match: Match) -> bool:
    """Проверить, что матч закрыт без игры и не менял счётчики побед.

    Снятие участника и проход без пары записывают победителя через
    ``QuerySet.update()``: рейтинг остаётся «Не применимо», статистика не растёт.
    Авто-RT по дедлайну тоже не учитывается.
    """
    is_unrated_walkover = (
        match.status == match.MatchStatus.WALKOVER
        and match.rating_status == match.RatingCalcStatus.NOT_APPLICABLE
    )
    return is_unrated_walkover or match.is_deadline_auto_rt()


def _match_outcomes(match: Match) -> dict[int, MatchOutcome]:
    """Определить исход матча для каждого участника.

    Args:
        match: Завершённый матч с загруженными командами.

    Returns:
        dict[int, MatchOutcome]: Исход по id игрока. Пусто, если матч закрыт
        без результата или не входит в статистику.
    """
    if _is_outside_statistics(match):
        return {}
    side1, side2 = _side_player_ids(match)

    if match.winner_team_id is not None:
        is_side1_winner = match.winner_team_id == match.team1_id
    elif match.winner_id is not None:
        is_side1_winner = match.winner_id in side1
    elif match.is_sparring_draw():
        return dict.fromkeys(side1 | side2, MatchOutcome.DRAW)
    elif match.is_no_show_walkover():
        return dict.fromkeys(side1 | side2, MatchOutcome.LOSS)
    else:
        return {}

    winners, losers = (side1, side2) if is_side1_winner else (side2, side1)
    return dict.fromkeys(winners, MatchOutcome.WIN) | dict.fromkeys(
        losers, MatchOutcome.LOSS
    )


def get_players_recent_form(
    player_ids: Iterable[int],
    sport: SportArg,
    limit: int = RECENT_FORM_LENGTH,
) -> dict[int, list[MatchOutcome]]:
    """Собрать исходы последних матчей набора игроков одним запросом.

    Args:
        player_ids: Идентификаторы игроков.
        sport: Код вида спорта.
        limit: Сколько последних матчей учитывать.

    Returns:
        dict[int, list[MatchOutcome]]: Исходы по id игрока от старых к новым.
        Игроки без учтённых матчей в словарь не попадают.
    """
    ids = list(player_ids)
    if not ids:
        return {}

    newest_first: dict[int, list[MatchOutcome]] = {}
    incomplete = set(ids)
    for match in _counted_matches(ids, sport).iterator(chunk_size=_MATCH_CHUNK_SIZE):
        for player_id, outcome in _match_outcomes(match).items():
            if player_id not in incomplete:
                continue
            outcomes = newest_first.setdefault(player_id, [])
            outcomes.append(outcome)
            if len(outcomes) >= limit:
                incomplete.discard(player_id)
        if not incomplete:
            break
    return {player_id: form[::-1] for player_id, form in newest_first.items()}
