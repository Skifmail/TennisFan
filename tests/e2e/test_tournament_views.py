"""E2E: публичные страницы турниров и матчей."""

from datetime import date, timedelta

from django.conf import settings
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.clubs.models import (
    Club,
)
from apps.core.geo import GeoRegion
from apps.core.models import GeoArea
from apps.tournaments.models import (
    Match,
    Tournament,
    TournamentStatus,
)
from apps.users.models import Player, User


class MyMatchesVisibilityTestCase(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(
            email="viewer@test.local",
            password="testpass123",
        )
        self.player = Player.objects.create(user=self.user)
        self.opponent = Player.objects.create(
            user=User.objects.create_user(
                email="opponent@test.local",
                password="testpass123",
            )
        )
        self.client.force_login(self.user)

    def test_my_matches_hides_club_tournaments(self) -> None:
        global_tournament = Tournament.objects.create(
            name="Глобальный турнир",
            slug="global-visible",
            city="Москва",
            start_date=date.today(),
            format="single_elimination",
        )
        club = Club.objects.create(
            name="Клуб",
            slug="club-hidden",
            city="Москва",
            address="ул. Пушкина, 1",
            email="club@test.local",
            admin_name="Администратор клуба",
        )
        club_tournament = Tournament.objects.create(
            name="Клубный турнир",
            slug="club-hidden-tournament",
            city="Москва",
            club=club,
            start_date=date.today(),
            format="single_elimination",
        )

        Match.objects.create(
            tournament=global_tournament,
            player1=self.player,
            player2=self.opponent,
            status=Match.MatchStatus.SCHEDULED,
        )
        Match.objects.create(
            tournament=club_tournament,
            player1=self.player,
            player2=self.opponent,
            status=Match.MatchStatus.SCHEDULED,
        )

        response = self.client.get(reverse("my_matches"), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Глобальный турнир")
        self.assertNotContains(response, "Клубный турнир")


class TournamentListCardStateTestCase(TestCase):
    def setUp(self) -> None:
        self.client = Client()
        self.user = User.objects.create_user(
            email="list-user@test.local",
            password="testpass123",
        )
        self.player = Player.objects.create(
            user=self.user, skill_level="amateur", gender="male"
        )
        self.opponent = Player.objects.create(
            user=User.objects.create_user(
                email="list-opponent@test.local",
                password="testpass123",
            )
        )
        self.client.force_login(self.user)

    def test_tournament_list_shows_actual_registration_state(self) -> None:
        registered = Tournament.objects.create(
            name="Уже записан",
            slug="already-registered",
            city="Москва",
            start_date=date.today(),
            format="single_elimination",
            status=TournamentStatus.UPCOMING,
        )
        registered.allowed_categories.create(category="amateur")
        registered.participants.add(self.player)

        bracket_closed = Tournament.objects.create(
            name="Сетка сформирована",
            slug="bracket-closed",
            city="Москва",
            start_date=date.today(),
            format="single_elimination",
            status=TournamentStatus.UPCOMING,
            bracket_generated=True,
        )
        bracket_closed.allowed_categories.create(category="amateur")

        completed = Tournament.objects.create(
            name="Завершённый турнир",
            slug="completed-tournament",
            city="Москва",
            start_date=date.today(),
            format="single_elimination",
            status=TournamentStatus.COMPLETED,
        )
        completed.allowed_categories.create(category="amateur")

        open_tournament = Tournament.objects.create(
            name="Открытый турнир",
            slug="open-tournament",
            city="Москва",
            start_date=date.today(),
            format="single_elimination",
            status=TournamentStatus.UPCOMING,
            is_one_day=True,
        )
        open_tournament.allowed_categories.create(category="amateur")

        response = self.client.get(reverse("tournament_list"), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Вы записаны")
        self.assertContains(response, "Регистрация закрыта")
        self.assertContains(response, completed.name)
        self.assertContains(response, "Турнир завершён")
        self.assertContains(
            response,
            reverse("tournament_register", kwargs={"slug": open_tournament.slug}),
        )

        completed_filter = self.client.get(
            reverse("tournament_list"),
            {"status": "completed"},
            secure=True,
        )
        self.assertEqual(completed_filter.status_code, 200)
        self.assertContains(completed_filter, completed.name)
        self.assertContains(completed_filter, "Турнир завершён")

        archive = self.client.get(reverse("tournament_archive"), secure=True)
        self.assertEqual(archive.status_code, 200)
        self.assertContains(archive, "Архив турниров")
        self.assertContains(archive, completed.name)
        self.assertNotContains(archive, open_tournament.name)

    def test_tournament_list_club_filter_limits_results(self) -> None:
        club = Club.objects.create(
            name="Фильтр-клуб",
            slug="list-filter-club",
            city="Москва",
            address="ул. 1",
            email="c@test.local",
            admin_name="Админ",
        )
        club_tm = Tournament.objects.create(
            name="Клубный для фильтра",
            slug="list-club-filtered",
            city="Москва",
            start_date=date.today(),
            format="single_elimination",
            status=TournamentStatus.UPCOMING,
            club=club,
        )
        club_tm.allowed_categories.create(category="amateur")
        platform_tm = Tournament.objects.create(
            name="Платформенный для фильтра",
            slug="list-platform-filtered",
            city="Москва",
            start_date=date.today(),
            format="single_elimination",
            status=TournamentStatus.UPCOMING,
        )
        platform_tm.allowed_categories.create(category="amateur")

        r_platform = self.client.get(
            reverse("tournament_list"),
            {"club": "__platform__"},
            secure=True,
        )
        self.assertEqual(r_platform.status_code, 200)
        self.assertContains(r_platform, platform_tm.name)
        self.assertNotContains(r_platform, club_tm.name)

        r_club_only = self.client.get(
            reverse("tournament_list"),
            {"club": "__club_only__"},
            secure=True,
        )
        self.assertEqual(r_club_only.status_code, 200)
        self.assertContains(r_club_only, club_tm.name)
        self.assertNotContains(r_club_only, platform_tm.name)

        r_club = self.client.get(
            reverse("tournament_list"),
            {"club": club.slug},
            secure=True,
        )
        self.assertEqual(r_club.status_code, 200)
        self.assertContains(r_club, club_tm.name)
        self.assertNotContains(r_club, platform_tm.name)

    def test_tournament_list_keeps_all_filter_fields_in_compact_panel(self) -> None:
        response = self.client.get(reverse("tournament_list"), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "tournaments-filters__toggle")
        self.assertContains(response, "Фильтры")
        self.assertContains(response, 'id="tournament-filter-region"')
        self.assertNotContains(response, 'id="tournament-filter-area"')
        self.assertContains(response, ">Вся Россия</option>")
        self.assertContains(response, 'id="tournament-filter-variant"')
        self.assertContains(response, 'id="tournament-filter-city"')
        self.assertContains(response, 'id="tournament-filter-category"')
        self.assertContains(response, 'id="tournament-filter-status"')
        self.assertContains(response, 'id="club-filter-list-toggle"')
        self.assertNotContains(response, "tournaments-filters__chip")
        self.assertNotContains(response, "Сбросить")

    def test_tournament_list_shows_active_filter_chips(self) -> None:
        response = self.client.get(
            reverse("tournament_list"),
            {"status": "upcoming", "city": "Химки"},
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "tournaments-filters__chip")
        self.assertContains(response, "Предстоящие")
        self.assertContains(response, "Химки")
        self.assertContains(response, "Сбросить")
        self.assertContains(response, 'class="tournaments-filters__count"')

    def test_tournament_list_shows_area_filter_after_region(self) -> None:
        """Выбранный регион показывает район из явно подготовленного справочника."""
        GeoArea.objects.update_or_create(
            slug="sever",
            defaults={
                "region": GeoRegion.MOSCOW,
                "name": "Север",
                "is_active": True,
            },
        )
        response = self.client.get(
            reverse("tournament_list"),
            {"region": "moscow"},
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="tournament-filter-region"')
        self.assertContains(response, 'id="tournament-filter-area"')
        self.assertContains(response, "Север")

    def test_tournament_list_hides_moscow_geo_for_other_city(self) -> None:
        response = self.client.get(
            reverse("tournament_list"),
            {"city": "Санкт-Петербург"},
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="tournament-filter-region"')
        self.assertNotContains(response, 'id="tournament-filter-area"')
        self.assertContains(response, 'id="tournament-filter-city"')


class MyMatchesOrderingTestCase(TestCase):
    """Ближайший матч первым в детальном списке «Мои матчи»."""

    def setUp(self) -> None:
        self.client = Client()
        self.user = User.objects.create_user(
            email="my-matches-order@test.local",
            password="x",
        )
        self.player = Player.objects.create(user=self.user)
        self.opponent = Player.objects.create(
            user=User.objects.create_user(
                email="my-matches-order-op@test.local",
                password="x",
            )
        )
        self.client.force_login(self.user)
        self.tournament = Tournament.objects.create(
            name="Турнир сортировки матчей",
            slug="my-matches-order-tm",
            city="Москва",
            start_date=date.today(),
            format="round_robin",
        )
        now = timezone.now()
        Match.objects.create(
            tournament=self.tournament,
            player1=self.player,
            player2=self.opponent,
            status=Match.MatchStatus.SCHEDULED,
            deadline=now + timedelta(days=28),
        )
        Match.objects.create(
            tournament=self.tournament,
            player1=self.player,
            player2=self.opponent,
            status=Match.MatchStatus.SCHEDULED,
            deadline=now + timedelta(days=7),
        )

    def test_tournament_matches_sorted_nearest_first(self) -> None:
        url = reverse("my_matches") + f"?tournament={self.tournament.slug}"
        response = self.client.get(url, secure=True)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        near = (timezone.now() + timedelta(days=7)).strftime("%d.%m.%Y")
        far = (timezone.now() + timedelta(days=28)).strftime("%d.%m.%Y")
        self.assertLess(content.index(near), content.index(far))


class MyMatchesGroupedDisplayTestCase(TestCase):
    """Единый сгруппированный вывод турнирных матчей и спаррингов на /tournaments/my/."""

    def setUp(self) -> None:
        self.client = Client()
        self.user = User.objects.create_user(
            email="grouped-viewer@test.local",
            password="testpass123",
            first_name="Алексей",
            last_name="Смирнов",
        )
        self.player = Player.objects.create(user=self.user)
        self.tournament_opponent = Player.objects.create(
            user=User.objects.create_user(
                email="grouped-tour-op@test.local",
                password="testpass123",
                first_name="Иван",
                last_name="Петров",
            )
        )
        self.sparring_opponent = Player.objects.create(
            user=User.objects.create_user(
                email="grouped-spar-op@test.local",
                password="testpass123",
                first_name="Дмитрий",
                last_name="Соколов",
            )
        )
        self.client.force_login(self.user)

    def test_sparring_only_user_sees_sparring_matches_immediately(self) -> None:
        Match.objects.create(
            match_type=Match.MatchType.SPARRING,
            tournament=None,
            player1=self.player,
            player2=self.sparring_opponent,
            status=Match.MatchStatus.SCHEDULED,
        )

        response = self.client.get(reverse("my_matches"), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Спарринги и личные встречи")
        self.assertContains(response, "Дмитрий Соколов")
        self.assertNotContains(response, "Турниров с вашими матчами не найдено")

    def test_mixed_matches_grouped_with_active_tournament_first(self) -> None:
        completed_tournament = Tournament.objects.create(
            name="Прошедший кубок",
            slug="grouped-completed-cup",
            city="Москва",
            start_date=date.today() - timedelta(days=10),
            format="round_robin",
            status=TournamentStatus.COMPLETED,
        )
        active_tournament = Tournament.objects.create(
            name="Активный кубок",
            slug="grouped-active-cup",
            city="Химки",
            start_date=date.today(),
            format="round_robin",
            status=TournamentStatus.ACTIVE,
        )
        Match.objects.create(
            tournament=completed_tournament,
            player1=self.player,
            player2=self.tournament_opponent,
            status=Match.MatchStatus.COMPLETED,
            winner=self.player,
            player1_set1=6,
            player2_set1=4,
            player1_set2=6,
            player2_set2=2,
        )
        Match.objects.create(
            tournament=active_tournament,
            player1=self.player,
            player2=self.tournament_opponent,
            status=Match.MatchStatus.SCHEDULED,
            deadline=timezone.now() + timedelta(days=5),
        )
        Match.objects.create(
            match_type=Match.MatchType.SPARRING,
            tournament=None,
            player1=self.player,
            player2=self.sparring_opponent,
            status=Match.MatchStatus.SCHEDULED,
        )

        response = self.client.get(reverse("my_matches"), secure=True)

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertContains(response, "Активный кубок")
        self.assertContains(response, "Прошедший кубок")
        self.assertContains(response, "Спарринги и личные встречи")
        self.assertContains(response, "Дмитрий Соколов")
        self.assertLess(
            content.index("Активный кубок"),
            content.index("Прошедший кубок"),
        )

    def test_filters_by_kind_status_search_and_legacy_sparring_param(self) -> None:
        tournament = Tournament.objects.create(
            name="Весенний турнир",
            slug="grouped-spring-cup",
            city="Одинцово",
            start_date=date.today(),
            format="round_robin",
            status=TournamentStatus.ACTIVE,
        )
        Match.objects.create(
            tournament=tournament,
            player1=self.player,
            player2=self.tournament_opponent,
            status=Match.MatchStatus.COMPLETED,
            winner=self.player,
            player1_set1=6,
            player2_set1=3,
            player1_set2=6,
            player2_set2=4,
        )
        Match.objects.create(
            match_type=Match.MatchType.SPARRING,
            tournament=None,
            player1=self.player,
            player2=self.sparring_opponent,
            status=Match.MatchStatus.SCHEDULED,
        )

        tournaments_only = self.client.get(
            reverse("my_matches"),
            {"kind": "tournaments"},
            secure=True,
        )
        self.assertEqual(tournaments_only.status_code, 200)
        self.assertContains(tournaments_only, "Весенний турнир")
        self.assertNotContains(tournaments_only, "Дмитрий Соколов")

        sparring_legacy = self.client.get(
            reverse("my_matches"),
            {"sparring": "1"},
            secure=True,
        )
        self.assertEqual(sparring_legacy.status_code, 200)
        self.assertContains(sparring_legacy, "Дмитрий Соколов")
        self.assertNotContains(sparring_legacy, "Весенний турнир")

        old_sparring_route = self.client.get(
            reverse("my_sparring_matches"),
            secure=True,
        )
        self.assertRedirects(
            old_sparring_route,
            f"{reverse('my_matches')}?kind=sparring",
            fetch_redirect_response=False,
        )

        active_only = self.client.get(
            reverse("my_matches"),
            {"status": "active"},
            secure=True,
        )
        self.assertEqual(active_only.status_code, 200)
        self.assertContains(active_only, "Дмитрий Соколов")
        self.assertNotContains(active_only, "Весенний турнир")

        completed_only = self.client.get(
            reverse("my_matches"),
            {"status": "completed"},
            secure=True,
        )
        self.assertEqual(completed_only.status_code, 200)
        self.assertContains(completed_only, "Весенний турнир")
        self.assertNotContains(completed_only, "Дмитрий Соколов")

        search_by_opponent = self.client.get(
            reverse("my_matches"),
            {"q": "соколов"},
            secure=True,
        )
        self.assertEqual(search_by_opponent.status_code, 200)
        self.assertContains(search_by_opponent, "Дмитрий Соколов")
        self.assertNotContains(search_by_opponent, "Весенний турнир")


class TournamentPublicListOrderingTestCase(TestCase):
    """Активные турниры выше предстоящих на главной и в /tournaments/."""

    def setUp(self) -> None:
        self.client = Client()
        self.active = Tournament.objects.create(
            name="Активный Воскресенск тест",
            slug="ordering-active-rr",
            city="Москва",
            start_date=date(2020, 1, 1),
            format="round_robin",
            status=TournamentStatus.ACTIVE,
        )
        self.upcoming = Tournament.objects.create(
            name="Набор Раменский тест",
            slug="ordering-upcoming-olympic",
            city="Москва",
            start_date=date.today() + timedelta(days=30),
            format="single_elimination",
            status=TournamentStatus.UPCOMING,
        )
        self.cancelled = Tournament.objects.create(
            name="Отменённый Королёв тест",
            slug="ordering-cancelled-rr",
            city="Москва",
            start_date=date.today() + timedelta(days=60),
            format="round_robin",
            status=TournamentStatus.CANCELLED,
        )
        self.completed = Tournament.objects.create(
            name="Завершённый Раменское тест",
            slug="ordering-completed-rr",
            city="Москва",
            start_date=date.today() - timedelta(days=14),
            end_date=date.today() - timedelta(days=7),
            format="round_robin",
            status=TournamentStatus.COMPLETED,
        )

    def test_tournament_list_shows_active_before_upcoming(self) -> None:
        response = self.client.get(reverse("tournament_list"), secure=True)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertLess(
            content.index(self.active.name),
            content.index(self.upcoming.name),
        )

    def test_tournament_list_shows_cancelled_last(self) -> None:
        response = self.client.get(reverse("tournament_list"), secure=True)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertLess(
            content.index(self.active.name),
            content.index(self.cancelled.name),
        )
        self.assertLess(
            content.index(self.upcoming.name),
            content.index(self.cancelled.name),
        )

    def test_tournament_list_shows_completed_before_cancelled(self) -> None:
        older_completed = Tournament.objects.create(
            name="Старый завершённый Подольск тест",
            slug="ordering-completed-old-rr",
            city="Москва",
            start_date=date.today() - timedelta(days=40),
            end_date=date.today() - timedelta(days=30),
            format="round_robin",
            status=TournamentStatus.COMPLETED,
        )
        response = self.client.get(reverse("tournament_list"), secure=True)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertLess(
            content.index(self.upcoming.name),
            content.index(self.completed.name),
        )
        self.assertLess(
            content.index(self.completed.name),
            content.index(older_completed.name),
        )
        self.assertLess(
            content.index(older_completed.name),
            content.index(self.cancelled.name),
        )

    def test_home_shows_active_before_upcoming(self) -> None:
        response = self.client.get(reverse("home"), secure=True)
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertLess(
            content.index(self.active.name),
            content.index(self.upcoming.name),
        )


class TournamentTablesListFiltersTestCase(TestCase):
    """Фильтры на странице «Турнирные таблицы»."""

    def setUp(self) -> None:
        self.client = Client()
        self.club = Club.objects.create(
            name="Клуб таблиц",
            slug="tables-filter-club",
            city="Москва",
            address="ул. 1",
            email="t@test.local",
            admin_name="Админ",
        )
        self.club_tournament = Tournament.objects.create(
            name="Клубный турнир таблиц",
            slug="tables-club-tm",
            city="Москва",
            start_date=date.today(),
            format="round_robin",
            status=TournamentStatus.UPCOMING,
            club=self.club,
        )
        self.platform_tournament = Tournament.objects.create(
            name="Платформенный турнир таблиц",
            slug="tables-platform-tm",
            city="Сочи",
            start_date=date.today(),
            format="round_robin",
            status=TournamentStatus.UPCOMING,
        )

    def test_tables_list_platform_filter_excludes_club_tournaments(self) -> None:
        url = reverse("tournament_tables_list")
        response = self.client.get(url, {"club": "__platform__"}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.platform_tournament.name)
        self.assertNotContains(response, self.club_tournament.name)

    def test_tables_list_club_only_filter_excludes_platform_tournaments(self) -> None:
        url = reverse("tournament_tables_list")
        response = self.client.get(url, {"club": "__club_only__"}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.club_tournament.name)
        self.assertNotContains(response, self.platform_tournament.name)

    def test_tables_list_city_filter(self) -> None:
        url = reverse("tournament_tables_list")
        response = self.client.get(url, {"city": "Сочи"}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.platform_tournament.name)
        self.assertNotContains(response, self.club_tournament.name)


class MatchDetailPlayerActionsTestCase(TestCase):
    def setUp(self) -> None:
        self.client = Client()
        self.user = User.objects.create_user(
            email="match-player@test.local",
            password="testpass123",
        )
        self.player = Player.objects.create(user=self.user)
        self.opponent = Player.objects.create(
            user=User.objects.create_user(
                email="match-opponent@test.local",
                password="testpass123",
            )
        )
        self.tournament = Tournament.objects.create(
            name="Турнир для матча",
            slug="match-detail-actions",
            city="Москва",
            start_date=date.today(),
            format="round_robin",
        )
        self.match = Match.objects.create(
            tournament=self.tournament,
            player1=self.player,
            player2=self.opponent,
            status=Match.MatchStatus.SCHEDULED,
        )
        self.client.force_login(self.user)

    def test_match_detail_shows_result_form_for_participant(self) -> None:
        response = self.client.get(
            reverse("match_detail", kwargs={"pk": self.match.pk}),
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Действия игрока")
        self.assertContains(response, "Сохранить результат")
        self.assertContains(response, "Неявка соперника")
        self.assertContains(response, "Моя неявка")

    def test_cancelled_match_hides_result_form_and_blocks_submission(self) -> None:
        """Для отменённого матча форма счёта скрыта, а отправка результата отклоняется."""
        cancelled_sparring = Match.objects.create(
            tournament=None,
            match_type=Match.MatchType.SPARRING,
            player1=self.player,
            player2=self.opponent,
            status=Match.MatchStatus.CANCELLED,
            deadline=timezone.now() - timedelta(days=5),
        )
        propose_url = reverse("propose_result", kwargs={"pk": cancelled_sparring.pk})

        for url in (
            reverse("match_detail", kwargs={"pk": cancelled_sparring.pk}),
            reverse("my_matches") + "?sparring=1",
            reverse("my_sparring_matches"),
        ):
            response = self.client.get(url, secure=True, follow=True)
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, propose_url)
            self.assertContains(response, "Матч отменён, внесение счёта недоступно.")

        detail_response = self.client.get(
            reverse("match_detail", kwargs={"pk": cancelled_sparring.pk}),
            secure=True,
        )
        self.assertFalse(detail_response.context["can_submit_result"])
        self.assertNotContains(detail_response, "обоим будет проставлен Walkover")

        post_response = self.client.post(
            propose_url,
            {"result": "win", "p1s1": "6", "p2s1": "4"},
            secure=True,
            follow=True,
        )
        self.assertEqual(post_response.status_code, 200)
        cancelled_sparring.refresh_from_db()
        self.assertEqual(cancelled_sparring.status, Match.MatchStatus.CANCELLED)
        self.assertIsNone(cancelled_sparring.winner)
        self.assertContains(post_response, "Матч отменён, внесение счёта недоступно.")


@override_settings(
    STORAGES={
        **settings.STORAGES,
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    }
)
class TournamentMatchResultOrderTestCase(TestCase):
    """Результаты в турнире вносятся по порядку дедлайнов."""

    def setUp(self) -> None:
        self.client = Client()
        self.user = User.objects.create_user(
            email="order-result@test.local",
            password="testpass123",
        )
        self.player = Player.objects.create(user=self.user)
        self.opponent = Player.objects.create(
            user=User.objects.create_user(
                email="order-result-op@test.local",
                password="testpass123",
            )
        )
        self.tournament = Tournament.objects.create(
            name="Порядок результатов",
            slug="result-order-rr",
            city="Москва",
            start_date=date.today(),
            format="round_robin",
            status=TournamentStatus.ACTIVE,
        )
        now = timezone.now()
        self.early_match = Match.objects.create(
            tournament=self.tournament,
            player1=self.player,
            player2=self.opponent,
            status=Match.MatchStatus.SCHEDULED,
            deadline=now + timedelta(days=7),
            round_index=1,
        )
        self.late_match = Match.objects.create(
            tournament=self.tournament,
            player1=self.player,
            player2=self.opponent,
            status=Match.MatchStatus.SCHEDULED,
            deadline=now + timedelta(days=14),
            round_index=2,
        )
        self.client.force_login(self.user)
        self._proposal_payload = {
            "result": "win",
            "p1s1": "6",
            "p2s1": "4",
            "p1s2": "6",
            "p2s2": "3",
        }

    def test_cannot_propose_result_for_later_match_first(self) -> None:
        response = self.client.post(
            reverse("propose_result", kwargs={"pk": self.late_match.pk}),
            self._proposal_payload,
            secure=True,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.late_match.result_proposals.count(), 0)
        detail = self.client.get(
            reverse("match_detail", kwargs={"pk": self.late_match.pk}),
            secure=True,
        )
        self.assertContains(detail, "Сначала завершите матч")
        self.assertNotContains(detail, 'name="p1s1"')

    def test_can_propose_after_earlier_match_completed(self) -> None:
        self.early_match.status = Match.MatchStatus.COMPLETED
        self.early_match.winner = self.player
        self.early_match.player1_set1 = 6
        self.early_match.player2_set1 = 4
        self.early_match.player1_set2 = 6
        self.early_match.player2_set2 = 3
        self.early_match.save()

        response = self.client.post(
            reverse("propose_result", kwargs={"pk": self.late_match.pk}),
            self._proposal_payload,
            secure=True,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.late_match.result_proposals.count(), 1)


class MatchDetailPlayerActionsRedirectTestCase(TestCase):
    def setUp(self) -> None:
        self.client = Client()
        self.user = User.objects.create_user(
            email="match-player-2@test.local",
            password="testpass123",
        )
        self.player = Player.objects.create(user=self.user)
        self.opponent = Player.objects.create(
            user=User.objects.create_user(
                email="match-opponent-2@test.local",
                password="testpass123",
            )
        )
        self.tournament = Tournament.objects.create(
            name="Турнир для матча 2",
            slug="match-detail-actions-2",
            city="Москва",
            start_date=date.today(),
            format="round_robin",
        )
        self.match = Match.objects.create(
            tournament=self.tournament,
            player1=self.player,
            player2=self.opponent,
            status=Match.MatchStatus.SCHEDULED,
        )
        self.client.force_login(self.user)

    def test_propose_result_redirects_back_to_match_detail_when_next_passed(
        self,
    ) -> None:
        next_url = reverse("match_detail", kwargs={"pk": self.match.pk})

        response = self.client.post(
            reverse("propose_result", kwargs={"pk": self.match.pk}),
            {
                "next": next_url,
                "result": "win",
                "p1s1": "6",
                "p2s1": "4",
                "p1s2": "6",
                "p2s2": "3",
            },
            secure=True,
        )

        self.assertRedirects(response, next_url, fetch_redirect_response=False)
        self.assertEqual(self.match.result_proposals.count(), 1)

    def test_match_detail_works_for_match_without_tournament(self) -> None:
        sparring_match = Match.objects.create(
            player1=self.player,
            player2=self.opponent,
            match_type=Match.MatchType.SPARRING,
            status=Match.MatchStatus.SCHEDULED,
        )

        response = self.client.get(
            reverse("match_detail", kwargs={"pk": sparring_match.pk}),
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Действия игрока")
