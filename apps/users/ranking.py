"""Рейтинговый балл игроков для главной страницы и страницы «Рейтинг».

FAN-рейтинг силы показывает уровень игры и не подходит для публичного
турнирного рейтинга: новичок с высоким стартовым уровнем оказался бы выше
игроков с победами, не сыграв ни одного матча. Поэтому позиция в рейтинге
считается отдельным баллом, в котором главное — реальные результаты.

Формула::

    Балл = 100 × Победы + 1 × Матчи + 1 × ПроцентПобед + Поправка

Балл целый: люди сравнивают то число, которое видят в карточке. Поправку
вносит организатор в админке, обычно она равна нулю.

При равном балле выше тот, у кого:

1. больше кубков: сначала первых мест, затем вторых, затем третьих;
2. выше процент побед;
3. выше FAN-рейтинг (только у сыгравших хотя бы один матч);
4. раньше дата регистрации.

Те же правила для участников описаны в ``templates/core/rules_rating.html``.
"""

from __future__ import annotations

from math import floor
from typing import TYPE_CHECKING

from django.db.models import (
    Case,
    Count,
    ExpressionWrapper,
    F,
    FloatField,
    IntegerField,
    OuterRef,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Floor

from apps.core.sports import Sport, SportArg, sport_code
from apps.users.models import PlayerSportProfile

if TYPE_CHECKING:
    from django.db.models import Field, QuerySet

# Вес одной победы. Вес матча в 100 раз меньше, поэтому победы остаются
# главным критерием рейтинга, а активность не может их заменить.
WIN_WEIGHT = 100.0
# Вес одного сыгранного матча: активность важна, но не заменяет победы.
MATCH_WEIGHT = 1.0
# Вес одного процента побед. 100% побед добавляют балл одной победы.
WIN_RATE_WEIGHT = 1.0
# Прибавка перед Floor: округление половины вверх одинаково в Python, SQLite
# и PostgreSQL, у которых собственный ROUND ведёт себя по-разному.
HALF = 0.5


def ranking_score(wins: int | None, matches: int | None, adjustment: int = 0) -> int:
    """Посчитать рейтинговый балл по числу побед и матчей.

    Args:
        wins: Количество побед игрока.
        matches: Количество сыгранных матчей.
        adjustment: Поправка организатора.

    Returns:
        int: Балл рейтинга. У нового игрока без матчей и поправки — 0.
    """
    wins = max(0, int(wins or 0))
    matches = max(0, int(matches or 0))
    win_rate = (wins * 100.0 / matches) if matches else 0.0
    score = wins * WIN_WEIGHT + matches * MATCH_WEIGHT + win_rate * WIN_RATE_WEIGHT
    return floor(score + HALF) + adjustment


def _padel_value(field_name: str, output_field: Field) -> Coalesce:
    """Взять поле падельного профиля игрока; без профиля — ноль."""
    profiles = PlayerSportProfile.objects.filter(
        player=OuterRef("pk"), sport=Sport.PADEL
    )
    return Coalesce(
        Subquery(profiles.values(field_name)[:1], output_field=output_field),
        Value(0),
        output_field=output_field,
    )


def _trophy_count(place: int, sport: SportArg) -> Coalesce:
    """Посчитать кубки игрока за указанное место.

    Args:
        place: Место в турнире (1–3).
        sport: Код вида спорта: теннисный кубок не помогает в паделе.

    Returns:
        Coalesce: Подзапрос с количеством, ``0`` без кубков.
    """
    from apps.tournaments.utils import trophy_results

    counts = (
        trophy_results(sport=sport_code(sport))
        .filter(player=OuterRef("pk"), trophy_place=place)
        .order_by()
        .values("player")
        .annotate(total=Count("pk"))
        .values("total")
    )
    return Coalesce(Subquery(counts, output_field=IntegerField()), Value(0))


def annotate_ranking(queryset: QuerySet, sport: SportArg) -> QuerySet:
    """Добавить к queryset игроков поля рейтингового балла.

    Для тенниса берутся счётчики ``Player``, для падела — профиль вида спорта.
    Отсутствующий профиль падела считается нулевой статистикой.

    Args:
        queryset: QuerySet модели ``Player``.
        sport: Код вида спорта.

    Returns:
        QuerySet: С аннотациями ``rank_wins``, ``rank_matches``,
        ``rank_adjustment``, ``rank_win_rate`` и ``rank_score``.
    """
    if sport_code(sport) == Sport.PADEL:
        queryset = queryset.annotate(
            rank_wins=_padel_value("matches_won", IntegerField()),
            rank_matches=_padel_value("matches_played", IntegerField()),
            rank_adjustment=_padel_value("ranking_adjustment", IntegerField()),
        )
    else:
        queryset = queryset.annotate(
            rank_wins=F("matches_won"),
            rank_matches=F("matches_played"),
            rank_adjustment=F("ranking_adjustment"),
        )

    queryset = queryset.annotate(
        rank_win_rate=Case(
            When(rank_matches=0, then=Value(0.0)),
            default=ExpressionWrapper(
                F("rank_wins") * Value(100.0) / F("rank_matches"),
                output_field=FloatField(),
            ),
            output_field=FloatField(),
        )
    )
    return queryset.annotate(
        rank_score=ExpressionWrapper(
            Floor(
                F("rank_wins") * Value(WIN_WEIGHT)
                + F("rank_matches") * Value(MATCH_WEIGHT)
                + F("rank_win_rate") * Value(WIN_RATE_WEIGHT)
                + Value(HALF),
                output_field=FloatField(),
            )
            + F("rank_adjustment"),
            output_field=FloatField(),
        )
    )


def order_by_ranking(queryset: QuerySet, sport: SportArg) -> QuerySet:
    """Отсортировать игроков по рейтинговому баллу.

    Порядок при равном балле описан в начале модуля. У игроков без матчей
    FAN-рейтинг не сравнивается: он равен уровню, который они указали сами.
    Последний ключ ``pk`` делает порядок стабильным между страницами пагинации.

    Args:
        queryset: QuerySet модели ``Player``.
        sport: Код вида спорта.

    Returns:
        QuerySet: Отсортированный queryset.
    """
    is_padel = sport_code(sport) == Sport.PADEL
    strength = (
        _padel_value("total_points", FloatField()) if is_padel else F("total_points")
    )
    return (
        annotate_ranking(queryset, sport)
        .annotate(
            rank_first_places=_trophy_count(1, sport),
            rank_second_places=_trophy_count(2, sport),
            rank_third_places=_trophy_count(3, sport),
            rank_strength=Case(
                When(rank_matches=0, then=Value(0.0)),
                default=strength,
                output_field=FloatField(),
            ),
        )
        .order_by(
            "-rank_score",
            "-rank_first_places",
            "-rank_second_places",
            "-rank_third_places",
            "-rank_win_rate",
            "-rank_strength",
            "created_at",
            "pk",
        )
    )
