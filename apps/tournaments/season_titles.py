"""Титулы «Чемпион сезона» для карточек рейтинга."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final

from apps.core.sports import SportArg, sport_code

CHAMPION_RANK: Final[int] = 1


@dataclass(frozen=True)
class SeasonTitle:
    """Первое место игрока по очкам завершённого сезона.

    Attributes:
        season_name: Название сезона («Зима» или «Лето»).
        season_year: Год начала сезона.
        points: Итоговые очки сезона.
    """

    season_name: str
    season_year: int
    points: int

    @property
    def label(self) -> str:
        """Подпись сезона вида «Лето 2026»."""
        return f"{self.season_name} {self.season_year}"


def get_players_season_titles(
    player_ids: Iterable[int], sport: SportArg
) -> dict[int, list[SeasonTitle]]:
    """Собрать чемпионские титулы набора игроков одним запросом.

    Args:
        player_ids: Идентификаторы игроков.
        sport: Код вида спорта.

    Returns:
        dict[int, list[SeasonTitle]]: Титулы по id игрока от новых к старым.
        Игроки без титулов в словарь не попадают.
    """
    from apps.tournaments.models import SeasonArchive

    ids = list(player_ids)
    if not ids:
        return {}

    # Зима начинается в октябре и новее лета того же года: «Зима» < «Лето».
    archives = (
        SeasonArchive.objects.filter(
            player_id__in=ids,
            final_rank=CHAMPION_RANK,
            sport=sport_code(sport),
        )
        .order_by("-season_year", "season_name")
        .values_list("player_id", "season_name", "season_year", "final_points")
    )

    titles: dict[int, list[SeasonTitle]] = {}
    for player_id, season_name, season_year, points in archives:
        titles.setdefault(player_id, []).append(
            SeasonTitle(season_name=season_name, season_year=season_year, points=points)
        )
    return titles
