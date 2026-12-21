"""Географическая и персональная сортировка публичной ленты турниров."""

from collections.abc import Iterable, Set
from typing import Literal, Protocol, cast

from django.db.models import Q

from apps.core.locality_proximity import LocalityProximityIndex
from apps.tournaments.models import (
    Tournament,
    TournamentStatus,
    TournamentWithdrawal,
)
from apps.users.models import Player

TournamentFeedSection = Literal["participating", "local", "other"]

PARTICIPATING_TOURNAMENT_STATUSES: tuple[str, ...] = cast(
    tuple[str, ...],
    (
        TournamentStatus.UPCOMING,
        TournamentStatus.ACTIVE,
        TournamentStatus.GROUP_STAGE,
        TournamentStatus.PLAYOFFS,
    ),
)


class _TournamentCardLocation(Protocol):
    """Временные поля карточки ленты, не сохраняемые в модели.

    Attributes:
        is_participating: Участвует ли текущий игрок в турнире.
        is_local: Принадлежит ли турнир городу игрока.
        distance_km: Расстояние до города турнира.
        feed_section: Раздел каталога («participating», «local», «other»).
    """

    is_participating: bool
    is_local: bool
    distance_km: float | None
    feed_section: TournamentFeedSection


def get_player_participating_tournament_ids(player: Player | None) -> set[int]:
    """Возвращает идентификаторы предстоящих и идущих турниров игрока без снятия.

    Учитываются как одиночные турниры (``participants``), так и парные
    (``teams__player1``, ``teams__player2``). Завершённые, отменённые и турниры,
    из которых игрок или его команда снялись, исключаются.

    Args:
        player: Профиль текущего игрока или ``None`` для гостя.

    Returns:
        Множество первичных ключей активных турниров игрока.
    """
    if player is None:
        return set()

    tournament_ids = set(
        Tournament.objects.filter(
            Q(participants=player)
            | Q(teams__player1=player)
            | Q(teams__player2=player),
            status__in=PARTICIPATING_TOURNAMENT_STATUSES,
        )
        .values_list("pk", flat=True)
        .distinct()
    )
    if not tournament_ids:
        return set()

    withdrawn_ids = set(
        TournamentWithdrawal.objects.filter(tournament_id__in=tournament_ids)
        .filter(Q(player=player) | Q(team__player1=player) | Q(team__player2=player))
        .values_list("tournament_id", flat=True)
        .distinct()
    )
    return tournament_ids - withdrawn_ids


def tournament_city_tokens(city: str) -> list[str]:
    """Разбивает поле города турнира на отдельные населённые пункты.

    В поле ``city`` можно указать несколько городов через запятую или точку с
    запятой (например, «Москва, Раменское, Домодедово»). Пустые части и
    повторы отбрасываются.

    Args:
        city: Значение ``Tournament.city``.

    Returns:
        Список населённых пунктов в исходном порядке.
    """
    tokens: list[str] = []
    seen: set[str] = set()
    for part in (city or "").replace(";", ",").split(","):
        token = part.strip()
        key = token.casefold()
        if token and key not in seen:
            seen.add(key)
            tokens.append(token)
    return tokens


def rank_tournaments_near_player(
    tournaments: Iterable[Tournament],
    *,
    viewer_city: str,
    participating_ids: Set[int] = frozenset(),
) -> list[Tournament]:
    """Ставит турниры игрока первыми, затем свой город и остальные по расстоянию.

    Если в поле города турнира перечислено несколько населённых пунктов, турнир
    считается местным при совпадении хотя бы одного из них с городом игрока, а
    расстояние берётся минимальное по всем указанным городам. Стабильная
    сортировка сохраняет исходный порядок статусов и дат внутри каждой группы.
    Неизвестные координаты не исключают турнир из выдачи.

    Args:
        tournaments: Турниры, уже отфильтрованные и упорядоченные по статусу.
        viewer_city: Населённый пункт зрителя (может быть пустым).
        participating_ids: ID активных турниров, в которых участвует зритель.

    Returns:
        Турниры с признаками ``is_participating``, ``is_local``,
        ``distance_km`` и ``feed_section`` для шаблона.
    """
    clean_city = viewer_city.strip()
    index = LocalityProximityIndex(clean_city) if clean_city else None
    ranked: list[tuple[int, bool, float, int, Tournament]] = []
    for position, tournament in enumerate(tournaments):
        is_local = False
        distances: list[float] = []
        if index is not None:
            for token in tournament_city_tokens(tournament.city):
                proximity = index.get(token)
                if proximity.is_local:
                    is_local = True
                if proximity.distance_km is not None:
                    distances.append(proximity.distance_km)
        distance_km = min(distances) if distances else None
        is_participating = tournament.pk in participating_ids

        card = cast(_TournamentCardLocation, tournament)
        card.is_participating = is_participating
        card.is_local = is_local
        card.distance_km = distance_km
        if is_participating:
            card.feed_section = "participating"
            sort_key = (0, False, 0.0, position)
        else:
            card.feed_section = "local" if is_local else "other"
            sort_key = (
                1,
                not is_local,
                distance_km if distance_km is not None else float("inf"),
                position,
            )
        ranked.append((*sort_key, tournament))
    ranked.sort(key=lambda row: row[:4])
    return [row[4] for row in ranked]
