"""Равный балл в рейтинге: кубки → процент побед → рейтинг → дата регистрации."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.clubs.models import Club
from apps.core.sports import Sport
from apps.tournaments.models import (
    SeasonArchive,
    TournamentPlayerResult,
    TournamentStatus,
)
from apps.users.models import Player, PlayerSportProfile
from tests.support.factories import make_player, make_tournament


class RankingTieTestCase(TestCase):
    """Общие помощники: игроки с одинаковым баллом и кубки за места."""

    def setUp(self) -> None:
        cache.clear()

    def _player(
        self,
        name: str,
        *,
        days: int,
        wins: int = 8,
        matches: int = 11,
        points: float = 2700.0,
        **fields: Any,
    ) -> Player:
        """Создать видимого в рейтинге игрока с заданной датой регистрации."""
        player = make_player(
            email_suffix=name, first_name=name, last_name="", points=points
        )
        Player.objects.filter(pk=player.pk).update(
            is_verified=True,
            matches_won=wins,
            matches_played=matches,
            created_at=timezone.now() - timedelta(days=days),
            **fields,
        )
        player.refresh_from_db()
        return player

    def _trophy(
        self,
        player: Player,
        place: int | None,
        *,
        round_eliminated: str = TournamentPlayerResult.RoundEliminated.SF,
        **tournament: Any,
    ) -> None:
        """Записать игроку место в завершённом турнире."""
        number = TournamentPlayerResult.objects.count() + 1
        TournamentPlayerResult.objects.create(
            tournament=make_tournament(
                name=f"Турнир {number}",
                slug=f"cup-{number}",
                **({"status": TournamentStatus.COMPLETED} | tournament),
            ),
            player=player,
            place=place,
            round_eliminated=round_eliminated,
        )

    def _names(self, sport: str = Sport.TENNIS, url_name: str = "rating") -> list[str]:
        """Имена игроков в порядке, который видит посетитель."""
        response = self.client.get(reverse(url_name), {"sport": sport}, secure=True)
        context = response.context
        assert context is not None
        if url_name == "rating":
            return [p.user.first_name for p in context["players_page"].object_list]
        return [p.user.first_name for p in context["top_players"]]


class RankingTrophyTieTests(RankingTieTestCase):
    """Первое, что решает спор при равном балле, — кубки."""

    def test_first_place_beats_rating_and_registration_date(self) -> None:
        """Победитель турнира выше финалиста с большим рейтингом и стажем."""
        winner = self._player("Победитель", days=10, points=2742.8)
        finalist = self._player("Финалист", days=90, points=2783.6)
        self._trophy(winner, 1)
        self._trophy(winner, 3)
        self._trophy(finalist, 2)
        self._trophy(finalist, 3)

        for url_name in ("rating", "home"):
            with self.subTest(page=url_name):
                self.assertEqual(
                    self._names(url_name=url_name), ["Победитель", "Финалист"]
                )

    def test_one_gold_beats_any_number_of_silver(self) -> None:
        """Как в олимпийском зачёте: сначала сравниваются только первые места."""
        silver = self._player("Серебро", days=90)
        gold = self._player("Золото", days=10)
        self._trophy(gold, 1)
        for _ in range(3):
            self._trophy(silver, 2)

        self.assertEqual(self._names(), ["Золото", "Серебро"])

    def test_second_and_third_places_break_further_ties(self) -> None:
        """При равных первых местах решают вторые, затем третьи."""
        nothing = self._player("Ничего", days=90)
        bronze = self._player("Бронза", days=50)
        silver = self._player("Серебро", days=10)
        for player in (nothing, bronze, silver):
            self._trophy(player, 1)
        self._trophy(bronze, 3)
        self._trophy(silver, 2)

        self.assertEqual(self._names(), ["Серебро", "Бронза", "Ничего"])

    def test_bracket_winner_without_place_counts_as_gold(self) -> None:
        """В одноэтапной сетке место не записано, победу даёт раунд вылета."""
        self._player("Без кубка", days=90)
        winner = self._player("Победитель", days=10)
        self._trophy(
            winner,
            None,
            round_eliminated=TournamentPlayerResult.RoundEliminated.WINNER,
        )

        self.assertEqual(self._names(), ["Победитель", "Без кубка"])

    def test_club_and_unfinished_tournaments_do_not_count(self) -> None:
        """Учитываются те же кубки, что видны в карточке: платформенные."""
        self._player("Раньше", days=90)
        later = self._player("Позже", days=10)
        club = Club.objects.create(
            name="Клуб",
            slug="club",
            city="Москва",
            address="Тестовая, 1",
            email="club@example.test",
            admin_name="Организатор",
        )
        self._trophy(later, 1, club=club)
        self._trophy(later, 1, status=TournamentStatus.ACTIVE)

        self.assertEqual(self._names(), ["Раньше", "Позже"])

    def test_trophies_never_beat_higher_score(self) -> None:
        """Кубки решают только равенство, балл остаётся главным."""
        champion = self._player("Чемпион", days=90, wins=7)
        self._player("Больше побед", days=10, wins=8)
        self._trophy(champion, 1)

        self.assertEqual(self._names(), ["Больше побед", "Чемпион"])

    def test_season_title_does_not_break_tie(self) -> None:
        """Титул сезона даётся за сумму очков и в споре не участвует."""
        self._player("Раньше", days=90)
        titled = self._player("Чемпион сезона", days=10)
        SeasonArchive.objects.create(
            player=titled,
            season_name="Лето",
            season_year=2026,
            final_points=340,
            final_rank=1,
            sport=Sport.TENNIS,
        )

        self.assertEqual(self._names(), ["Раньше", "Чемпион сезона"])


class RankingNextTieTests(RankingTieTestCase):
    """Если кубки равны: процент побед, рейтинг и дата регистрации."""

    def test_equal_visible_score_is_a_tie(self) -> None:
        """Балл сравнивается целым, как в карточке, а не по скрытой дроби."""
        # 1 из 10 — ровно 120; 1 из 9 — 120,11. На экране у обоих 120.
        self._player("Дробь", days=90, wins=1, matches=9)
        gold = self._player("Золото", days=10, wins=1, matches=10)
        self._trophy(gold, 1)

        self.assertEqual(self._names(), ["Золото", "Дробь"])

    def test_better_win_rate_wins(self) -> None:
        """2 из 10 и 2 из 20 дают по 230 баллов, но процент разный."""
        self._player("Десять процентов", days=90, wins=2, matches=20, points=4000.0)
        self._player("Двадцать процентов", days=10, wins=2, matches=10, points=2000.0)

        self.assertEqual(self._names(), ["Двадцать процентов", "Десять процентов"])

    def test_rating_then_registration_date(self) -> None:
        """Рейтинг сравнивается раньше даты, дата — последней."""
        self._player("Новый", days=10, points=2700.0)
        self._player("Старый", days=90, points=2700.0)
        self._player("Сильный", days=5, points=2800.0)

        self.assertEqual(self._names(), ["Сильный", "Старый", "Новый"])

    def test_players_without_matches_ignore_declared_strength(self) -> None:
        """Заявленный при регистрации уровень не поднимает без матчей."""
        self._player("Сильный новичок", days=1, wins=0, matches=0, points=7000.0)
        self._player("Первый", days=90, wins=0, matches=0, points=1500.0)

        self.assertEqual(self._names(), ["Первый", "Сильный новичок"])


class RankingSportTieTests(RankingTieTestCase):
    """Кубки, рейтинг и поправка берутся только из своего вида спорта."""

    def _padel(self, player: Player, points: float, adjustment: int = 0) -> None:
        """Добавить игроку падельный профиль с одинаковым баллом."""
        PlayerSportProfile.objects.create(
            player=player,
            sport=Sport.PADEL,
            total_points=points,
            matches_won=8,
            matches_played=11,
            entry_level_set=True,
            ranking_adjustment=adjustment,
        )

    def test_tennis_trophy_does_not_help_in_padel(self) -> None:
        """Теннисный кубок не поднимает в паделе и не виден в его карточке."""
        tennis = self._player("Теннисист", days=90)
        padel = self._player("Паделист", days=10)
        for player in (tennis, padel):
            self._padel(player, 2700.0)
        self._trophy(tennis, 1, sport=Sport.TENNIS)
        self._trophy(padel, 3, sport=Sport.PADEL)

        self.assertEqual(self._names(Sport.PADEL), ["Паделист", "Теннисист"])
        self.assertEqual(self._names(Sport.TENNIS), ["Теннисист", "Паделист"])
        response = self.client.get(reverse("rating"), {"sport": "padel"}, secure=True)
        self.assertContains(response, "trophy-place-3.png")
        self.assertNotContains(response, "trophy-place-1.png")

    def test_all_sports_filter_shows_tennis_trophies(self) -> None:
        """На главной с ``sport=all`` порядок теннисный, кубки тоже видны."""
        self._trophy(self._player("Теннисист", days=90), 1, sport=Sport.TENNIS)

        response = self.client.get(reverse("home"), {"sport": "all"}, secure=True)

        self.assertContains(response, "trophy-place-1.png")

    def test_padel_uses_own_rating_and_adjustment(self) -> None:
        """Для падела берутся рейтинг и поправка падельного профиля."""
        first = self._player("Первый", days=90, points=5000.0, ranking_adjustment=50)
        second = self._player("Второй", days=50, points=1500.0)
        third = self._player("Третий", days=10, points=1500.0)
        self._padel(first, 2000.0)
        self._padel(second, 3000.0)
        self._padel(third, 1500.0, adjustment=1)

        self.assertEqual(self._names(Sport.PADEL), ["Третий", "Второй", "Первый"])


class RankingAdjustmentTests(RankingTieTestCase):
    """Ручная поправка организатора входит в балл и видна в подсказке."""

    def test_one_point_wins_the_tie(self) -> None:
        """Одного балла достаточно, чтобы решить спор вручную."""
        leader = self._player("Лидер", days=90)
        self._trophy(leader, 1)
        self._player("Поднятый", days=10, ranking_adjustment=1)

        for url_name in ("rating", "home"):
            with self.subTest(page=url_name):
                self.assertEqual(self._names(url_name=url_name), ["Поднятый", "Лидер"])

    def test_hint_explains_adjustment(self) -> None:
        """Расчёт в подсказке сходится с баллом и называет поправку."""
        self._player("Плюс", days=90, ranking_adjustment=6)
        self._player("Минус", days=10, ranking_adjustment=-4)

        response = self.client.get(reverse("rating"), secure=True)

        self.assertContains(response, "8 × 100 + 11 + 73 + 6 = 890")
        self.assertContains(response, "8 × 100 + 11 + 73 − 4 = 880")
        self.assertContains(response, "поправка организатора", count=2)

    def test_no_adjustment_is_not_mentioned(self) -> None:
        """Без поправки подсказка остаётся прежней."""
        self._player("Обычный", days=90)

        response = self.client.get(reverse("rating"), secure=True)

        self.assertContains(response, "8 × 100 + 11 + 73 = 884")
        self.assertNotContains(response, "поправка организатора")
