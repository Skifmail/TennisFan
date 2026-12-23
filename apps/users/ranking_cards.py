"""Подготовка игроков к выводу в карточках рейтинга (главная и «Рейтинг»)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Final

from apps.core.sports import SportArg, sport_code

if TYPE_CHECKING:
    from apps.users.models import Player

PODIUM_SIZE: Final[int] = 3


def prepare_ranking_cards(
    players: Sequence[Player],
    sport: SportArg,
    *,
    start_position: int = 1,
    has_podium: bool = True,
) -> None:
    """Дополнить игроков данными карточки: место, титулы, кубки и форма.

    Для падела профиль вида спорта должен быть применён заранее, иначе
    ``matches_played`` покажет теннисную статистику.

    Args:
        players: Игроки страницы в порядке рейтинга.
        sport: Код вида спорта.
        start_position: Место первого игрока страницы.
        has_podium: Выделять ли первые три места. Для поиска по имени —
            ``False``: первый найденный не обязательно лидер рейтинга.
    """
    from apps.tournaments.recent_form import get_players_recent_form
    from apps.tournaments.season_titles import get_players_season_titles
    from apps.tournaments.utils import get_players_trophies_map

    player_ids = [player.pk for player in players]
    trophies_map = get_players_trophies_map(player_ids)
    form_map = get_players_recent_form(player_ids, sport)
    titles_map = get_players_season_titles(player_ids, sport)

    for position, player in enumerate(players, start=start_position):
        is_on_podium = (
            has_podium and position <= PODIUM_SIZE and player.matches_played > 0
        )
        # Вид спорта для get_rating_changes(): иначе падел покажет дельту тенниса.
        player._profile_sport = sport_code(sport)
        player.position = position
        player.podium_place = position if is_on_podium else None
        player.trophies = trophies_map.get(player.pk, [])
        player.recent_form = form_map.get(player.pk, [])
        player.season_titles = titles_map.get(player.pk, [])
