"""Карточки рейтинга: флаг страны, стаж на платформе, места и форма игрока."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from zoneinfo import ZoneInfo

from apps.core.sports import Sport
from apps.sparring.models import SparringInvitation
from apps.tournaments.models import Match, SeasonArchive, TournamentTeam
from apps.tournaments.recent_form import MatchOutcome, get_players_recent_form
from apps.tournaments.season_titles import get_players_season_titles
from apps.users.models import Player, User
from apps.users.ranking_cards import prepare_ranking_cards
from tests.support.factories import make_player, make_tournament

MOSCOW = ZoneInfo("Europe/Moscow")


def _make_rated_player(suffix: str, **fields: Any) -> Player:
    """Создать игрока, видимого в рейтинге, с заданными полями анкеты."""
    player = make_player(
        email_suffix=suffix,
        first_name=fields.pop("first_name", "Игрок"),
        last_name=fields.pop("last_name", suffix.title()),
    )
    Player.objects.filter(pk=player.pk).update(is_verified=True, **fields)
    player.refresh_from_db()
    return player


class RankingCardMarkupTests(TestCase):
    """Главная и страница рейтинга показывают одинаковую карточку игрока."""

    def setUp(self) -> None:
        cache.clear()
        self.player = _make_rated_player(
            "champion",
            first_name="Арман",
            last_name="Чемпионов",
            country="KZ",
            city="Алматы",
            matches_played=11,
            matches_won=8,
        )
        User.objects.filter(pk=self.player.user_id).update(
            date_joined=datetime(2026, 2, 4, 12, 0, tzinfo=MOSCOW)
        )

    def test_card_shows_country_flag_with_name_tooltip(self) -> None:
        """Флаг берётся из профиля, а название страны доступно в подсказке."""
        for url_name in ("home", "rating"):
            with self.subTest(page=url_name):
                response = self.client.get(reverse(url_name), secure=True)

                self.assertContains(response, "iti__flag iti__kz")
                self.assertContains(response, 'data-tooltip="Казахстан"')
                self.assertContains(response, 'aria-label="Страна: Казахстан"')

    def test_card_shows_registration_date(self) -> None:
        """В карточке указана дата регистрации учётной записи."""
        for url_name in ("home", "rating"):
            with self.subTest(page=url_name):
                response = self.client.get(reverse(url_name), secure=True)

                self.assertContains(response, "на платформе с")
                self.assertContains(response, "4 февраля 2026")

    def test_card_shows_ranking_score_and_record(self) -> None:
        """Балл, по которому построен рейтинг, виден без наведения."""
        response = self.client.get(reverse("rating"), secure=True)

        self.assertContains(
            response, '<dd class="rank-card__value">884</dd>', html=True
        )
        self.assertContains(response, "72,7%")
        self.assertContains(response, "--win-rate: 72.7%")
        self.assertContains(response, "Алматы")
        self.assertContains(
            response, '<dt class="rank-card__label">Последние матчи</dt>', html=True
        )


class RankingScoreHintTests(TestCase):
    """Подсказка объясняет, что такое «Балл» и как он получился у игрока."""

    def setUp(self) -> None:
        cache.clear()

    def test_hint_explains_score_with_player_numbers(self) -> None:
        """Текст и расчёт видны на обеих страницах, слагаемые сходятся с баллом."""
        _make_rated_player("scored", matches_played=11, matches_won=8)

        for url_name in ("home", "rating"):
            with self.subTest(page=url_name):
                response = self.client.get(reverse(url_name), secure=True)

                self.assertContains(response, "Чем больше баллов, тем выше место")
                self.assertContains(response, "8 × 100 + 11 + 73 = 884")
                self.assertContains(response, "js/rank_card_hint.js")

    def test_hint_uses_unrounded_win_rate(self) -> None:
        """Процент округляется один раз, иначе сумма расходилась бы с баллом."""
        # 5 из 11 — это 45,4545…%, а win_rate с одним знаком даёт 45,5 → 46.
        _make_rated_player("rounding", matches_played=11, matches_won=5)

        response = self.client.get(reverse("rating"), secure=True)

        self.assertContains(response, "5 × 100 + 11 + 45 = 556")


class SeasonTitleTests(TestCase):
    """Титул «Чемпион сезона» в рейтинге совпадает с профилем игрока."""

    def setUp(self) -> None:
        cache.clear()
        self.champion = _make_rated_player("titled", matches_played=5, matches_won=4)
        self.runner_up = _make_rated_player("second", matches_played=5, matches_won=3)

    def _archive(self, player: Player, name: str, year: int, **fields: Any) -> None:
        """Записать итог сезона в архив."""
        defaults: dict[str, Any] = {
            "final_points": 340,
            "final_rank": 1,
            "sport": Sport.TENNIS,
        }
        SeasonArchive.objects.create(
            player=player, season_name=name, season_year=year, **(defaults | fields)
        )

    def _labels(self, player: Player, sport: str = Sport.TENNIS) -> list[str]:
        """Вернуть подписи титулов одного игрока."""
        titles = get_players_season_titles([player.pk], sport).get(player.pk, [])
        return [title.label for title in titles]

    def test_single_title_shows_season_on_both_pages(self) -> None:
        """Один титул подписан сезоном, второе место титула не даёт."""
        self._archive(self.champion, "Лето", 2026)
        self._archive(self.runner_up, "Лето", 2026, final_rank=2, final_points=200)

        for url_name in ("home", "rating"):
            with self.subTest(page=url_name):
                response = self.client.get(reverse(url_name), secure=True)

                self.assertContains(response, "Чемпион · Лето 2026", count=1)
                self.assertContains(response, "Лето 2026 — 340 очков", count=1)

    def test_several_titles_are_counted_and_listed(self) -> None:
        """Несколько титулов сворачиваются в число, список — в подсказке."""
        self._archive(self.champion, "Лето", 2026)
        self._archive(self.champion, "Зима", 2025, final_points=121)

        response = self.client.get(reverse("rating"), secure=True)

        self.assertContains(response, "Чемпион 2 сезонов")
        self.assertContains(response, "Лето 2026 — 340 очков")
        self.assertContains(response, "Зима 2025 — 121 очко")

    def test_no_badge_without_titles(self) -> None:
        """У игроков без титулов бейджа нет."""
        response = self.client.get(reverse("rating"), secure=True)

        self.assertNotContains(response, "rank-card__champion")

    def test_titles_go_from_newest_season(self) -> None:
        """Зима начинается в октябре, поэтому она новее лета того же года."""
        self._archive(self.champion, "Зима", 2025)
        self._archive(self.champion, "Лето", 2026)
        self._archive(self.champion, "Зима", 2026)

        self.assertEqual(
            self._labels(self.champion), ["Зима 2026", "Лето 2026", "Зима 2025"]
        )

    def test_titles_belong_to_selected_sport(self) -> None:
        """Теннисный титул не показывается в рейтинге падела."""
        self._archive(self.champion, "Лето", 2026)

        self.assertEqual(self._labels(self.champion), ["Лето 2026"])
        self.assertEqual(self._labels(self.champion, Sport.PADEL), [])

    def test_titles_use_single_query(self) -> None:
        """Титулы всей страницы собираются одним запросом, пустой — без него."""
        self._archive(self.champion, "Лето", 2026)

        with self.assertNumQueries(1):
            get_players_season_titles(
                [self.champion.pk, self.runner_up.pk], Sport.TENNIS
            )
        with self.assertNumQueries(0):
            self.assertEqual(get_players_season_titles([], Sport.TENNIS), {})


class RankingPositionTests(TestCase):
    """Места продолжаются между страницами, пьедестал не раздаётся зря."""

    def setUp(self) -> None:
        cache.clear()

    def test_second_page_continues_positions(self) -> None:
        """На второй странице нумерация не начинается заново с первого места."""
        for index in range(52):
            _make_rated_player(
                f"p{index:02d}", matches_played=60, matches_won=60 - index
            )

        response = self.client.get(reverse("rating"), {"page": 2}, secure=True)

        players = list(response.context["players_page"].object_list)
        self.assertEqual([p.position for p in players], [51, 52])
        self.assertEqual([p.podium_place for p in players], [None, None])
        self.assertEqual(
            [row["rank"] for row in response.context["rating_data"]], [51, 52]
        )

    def test_podium_requires_played_matches(self) -> None:
        """Игрок без матчей не получает оформление призового места."""
        _make_rated_player("active", matches_played=3, matches_won=2)
        _make_rated_player("newbie", matches_played=0, matches_won=0)

        response = self.client.get(reverse("rating"), secure=True)

        players = list(response.context["players_page"].object_list)
        self.assertEqual([p.podium_place for p in players], [1, None])

    def test_name_search_does_not_award_podium(self) -> None:
        """Первый в поисковой выдаче — не обязательно первый в рейтинге."""
        _make_rated_player("leader", matches_played=9, matches_won=9)
        _make_rated_player(
            "searched", last_name="Искомый", matches_played=3, matches_won=1
        )

        response = self.client.get(reverse("rating"), {"q": "Искомый"}, secure=True)

        players = list(response.context["players_page"].object_list)
        self.assertEqual([p.podium_place for p in players], [None])


class RecentFormTests(TestCase):
    """Форма игрока считается по учтённым в статистике матчам."""

    def setUp(self) -> None:
        self.tournament = make_tournament()
        self.player = _make_rated_player("hero")
        self.rival = _make_rated_player("rival")

    def _add_match(self, days_ago: int, **fields: Any) -> Match:
        """Записать завершённый матч без запуска сигналов пересчёта рейтинга."""
        defaults: dict[str, Any] = {
            "tournament": self.tournament,
            "player1": self.player,
            "player2": self.rival,
            "sport": Sport.TENNIS,
            "status": Match.MatchStatus.COMPLETED,
            "completed_datetime": timezone.now() - timedelta(days=days_ago),
            "rating_status": Match.RatingCalcStatus.CALCULATED,
        }
        return Match.objects.bulk_create([Match(**(defaults | fields))])[0]

    def _form(self, player: Player, sport: str = Sport.TENNIS) -> list[MatchOutcome]:
        """Вернуть форму одного игрока."""
        return get_players_recent_form([player.pk], sport).get(player.pk, [])

    def test_keeps_last_five_matches_from_old_to_new(self) -> None:
        """Берутся пять последних матчей, самый свежий стоит последним."""
        self._add_match(9, winner=self.player)
        self._add_match(5, winner=self.rival)
        self._add_match(4, winner=self.player)
        self._add_match(3, winner=self.player)
        self._add_match(2, winner=self.player)
        self._add_match(1, winner=self.rival)

        win, loss = MatchOutcome.WIN, MatchOutcome.LOSS
        self.assertEqual(self._form(self.player), [loss, win, win, win, loss])
        self.assertEqual(self._form(self.rival), [win, loss, loss, loss, win])

    def test_team_partner_shares_match_outcome(self) -> None:
        """В парном матче исход получают оба игрока команды."""
        partner = _make_rated_player("partner")
        opponent = _make_rated_player("opponent")
        team1 = TournamentTeam.objects.create(
            tournament=self.tournament, player1=self.player, player2=partner
        )
        team2 = TournamentTeam.objects.create(
            tournament=self.tournament, player1=self.rival, player2=opponent
        )
        self._add_match(
            1, player1=None, player2=None, team1=team1, team2=team2, winner_team=team2
        )

        self.assertEqual(self._form(partner), [MatchOutcome.LOSS])
        self.assertEqual(self._form(opponent), [MatchOutcome.WIN])

    def test_doubles_sparring_partner_wins_with_side(self) -> None:
        """В парном спарринге победа записана на одного игрока, но её делят оба."""
        partner = _make_rated_player("sparring-partner")
        opponent = _make_rated_player("sparring-opponent")
        self._add_match(
            1,
            tournament=None,
            match_type=Match.MatchType.SPARRING,
            partner1=partner,
            partner2=opponent,
            winner=self.player,
        )

        self.assertEqual(self._form(partner), [MatchOutcome.WIN])
        self.assertEqual(self._form(opponent), [MatchOutcome.LOSS])

    def test_sparring_draw_and_mutual_no_show(self) -> None:
        """Ничья в спарринге — отдельный исход, обоюдная неявка — поражение обоим."""
        self._add_match(
            2,
            tournament=None,
            match_type=Match.MatchType.SPARRING,
            player1_set1=6,
            player2_set1=4,
            player1_set2=4,
            player2_set2=6,
        )
        self._add_match(1, status=Match.MatchStatus.WALKOVER)

        expected = [MatchOutcome.DRAW, MatchOutcome.LOSS]
        self.assertEqual(self._form(self.player), expected)
        self.assertEqual(self._form(self.rival), expected)

    def test_skips_matches_outside_statistics(self) -> None:
        """Проход, авто-RT, дружеский спарринг и чужой спорт не влияют на форму."""
        bye = _make_rated_player("bye", is_bye=True)
        self._add_match(6, player2=bye, winner=self.player)
        self._add_match(
            5,
            winner=self.player,
            status=Match.MatchStatus.WALKOVER,
            rating_status=Match.RatingCalcStatus.NOT_APPLICABLE,
            player1_set1=0,
            player2_set1=0,
        )
        friendly = self._add_match(
            4,
            tournament=None,
            match_type=Match.MatchType.SPARRING,
            winner=self.player,
        )
        SparringInvitation.objects.create(
            inviter=self.player, invitee=self.rival, is_friendly=True, match=friendly
        )
        self._add_match(3, winner=self.player, sport=Sport.PADEL)
        self._add_match(2, status=Match.MatchStatus.SCHEDULED)
        self._add_match(1, status=Match.MatchStatus.COMPLETED)

        self.assertEqual(self._form(self.player), [])
        self.assertEqual(self._form(self.player, Sport.PADEL), [MatchOutcome.WIN])

    def test_skips_wins_awarded_without_a_match(self) -> None:
        """Снятие соперника и проход без пары не дают победу в форме.

        Такие матчи закрываются через ``QuerySet.update()``: победитель записан,
        но ни рейтинг, ни счётчики побед не меняются.
        """
        awarded = {
            "winner": self.player,
            "status": Match.MatchStatus.WALKOVER,
            "rating_status": Match.RatingCalcStatus.NOT_APPLICABLE,
        }
        self._add_match(2, **awarded)
        self._add_match(1, player2=None, **awarded)

        self.assertEqual(self._form(self.player), [])
        self.assertEqual(self._form(self.rival), [])

    def test_counted_no_show_walkover_is_win(self) -> None:
        """Неявка соперника учтена в статистике, поэтому входит в форму."""
        self._add_match(1, winner=self.player, status=Match.MatchStatus.WALKOVER)

        self.assertEqual(self._form(self.player), [MatchOutcome.WIN])
        self.assertEqual(self._form(self.rival), [MatchOutcome.LOSS])

    def test_padel_card_uses_padel_rating_change(self) -> None:
        """На паделе показано изменение после падел-матча, а не теннисного."""
        self._add_match(1, winner=self.player, rating_delta_player1=40.0)
        self._add_match(
            2, winner=self.rival, sport=Sport.PADEL, rating_delta_player1=-15.0
        )

        prepare_ranking_cards([self.player], Sport.PADEL)

        self.assertEqual(self.player.get_rating_changes()["fan"]["delta"], -15.0)

    def test_outcome_letters_are_distinct(self) -> None:
        """Победа и поражение различаются буквой, а не только цветом."""
        letters = [outcome.letter for outcome in MatchOutcome]

        self.assertEqual(letters, ["В", "П", "Н"])

    def test_uses_single_query_for_all_players(self) -> None:
        """Форма всей страницы рейтинга собирается одним запросом."""
        for days_ago in range(1, 8):
            self._add_match(days_ago, winner=self.player)

        with self.assertNumQueries(1):
            form = get_players_recent_form(
                [self.player.pk, self.rival.pk], Sport.TENNIS
            )

        self.assertEqual(set(form), {self.player.pk, self.rival.pk})

    def test_empty_player_list_makes_no_queries(self) -> None:
        """Пустая выдача рейтинга не обращается к таблице матчей."""
        with self.assertNumQueries(0):
            self.assertEqual(get_players_recent_form([], Sport.TENNIS), {})
