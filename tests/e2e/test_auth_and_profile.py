"""Автотесты Tennison."""

from datetime import date, timedelta

from django.template.loader import get_template
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.clubs.models import Club
from apps.tournaments.models import Match, Tournament
from apps.users.models import Player, User


class GlobalProfileIsolationTestCase(TestCase):
    def setUp(self) -> None:
        self.client = Client()
        self.user = User.objects.create_user(
            email="player@test.local",
            password="testpass123",
            first_name="Леонид",
            last_name="Ермолаев",
        )
        self.player = Player.objects.create(user=self.user)
        self.opponent = Player.objects.create(
            user=User.objects.create_user(
                email="opponent@test.local",
                password="testpass123",
                first_name="Александр",
                last_name="Шатайло",
            )
        )
        self.client.force_login(self.user)

    def test_global_profile_hides_club_tournament_matches(self) -> None:
        global_tournament = Tournament.objects.create(
            name="Глобальный турнир",
            slug="global-profile-visible",
            city="Москва",
            start_date=date.today(),
            format="single_elimination",
        )
        club = Club.objects.create(
            name="Клуб",
            slug="club-profile-hidden",
            city="Москва",
            address="ул. Пушкина, 1",
            email="club@test.local",
            admin_name="Администратор клуба",
        )
        club_tournament = Tournament.objects.create(
            name="Клубный турнир",
            slug="club-profile-hidden-tournament",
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

        response = self.client.get(
            reverse("profile", kwargs={"pk": self.player.pk}),
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Глобальный турнир")
        self.assertNotContains(response, "Клубный турнир")

    def test_profile_rating_trend_sums_all_match_deltas(self) -> None:
        """Тренд рейтинга учитывает изменение первого матча периода."""
        template_source = get_template("users/profile.html").template.source

        self.assertIn(
            "fanMatchData.reduce(function(total, item)",
            template_source,
        )
        self.assertIn(
            "return total + Number(item.fan_delta || 0);",
            template_source,
        )
        self.assertNotIn(
            "latestPoint - fanMatchData[0].points",
            template_source,
        )

    def test_own_profile_starts_with_card_without_application_links(self) -> None:
        """Над карточкой профиля нет ссылок на заявки: для них есть меню и каталог."""
        url = reverse("profile", kwargs={"pk": self.player.pk})

        html = self.client.get(url, secure=True).content.decode()

        above_card = html.split('data-sport-swap="profile"', 1)[1].split(
            "profile-card--wide", 1
        )[0]
        self.assertNotIn("<a ", above_card)
        self.assertNotIn(reverse("stringer_application"), html)
        self.assertEqual(html.count(f'href="{reverse("my_applications")}"'), 1)

    def test_profile_displays_zero_games_in_match_sets(self) -> None:
        """В карточке матча профиля счёт 0 геймов в сете отображается как 0, а не прочерк."""
        Match.objects.create(
            match_type=Match.MatchType.SPARRING,
            player1=self.player,
            player2=self.opponent,
            winner=self.opponent,
            status=Match.MatchStatus.COMPLETED,
            completed_datetime=timezone.now(),
            deadline=timezone.now() + timedelta(days=1),
            player1_set1=0,
            player2_set1=6,
            player1_set2=6,
            player2_set2=0,
            player1_set3=None,
            player2_set3=None,
        )

        response = self.client.get(
            reverse("profile", kwargs={"pk": self.player.pk}),
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            "<td>0</td>\n                                <td>6</td>\n                                <td>—</td>",
            html=True,
        )
        self.assertContains(
            response,
            "<td>6</td>\n                                <td>0</td>\n                                <td>—</td>",
            html=True,
        )


class AuthEmailCaseInsensitiveLoginTestCase(TestCase):
    def setUp(self) -> None:
        self.client = Client()
        self.password = "testpass123"
        self.user = User.objects.create_user(
            email="tennis@tennisfan.ru",
            password=self.password,
            first_name="Тест",
            last_name="Пользователь",
        )

    def test_login_with_mixed_case_email_works(self) -> None:
        response = self.client.post(
            reverse("auth"),
            data={"username": "Tennis@tennisfan.ru", "password": self.password},
            secure=True,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("home"))
        self.assertEqual(
            str(self.client.session.get("_auth_user_id")), str(self.user.pk)
        )


class NotificationUnreadCacheTestCase(TestCase):
    """Тесты сброса бейджа непрочитанных уведомлений."""

    def setUp(self) -> None:
        self.client = Client()
        self.user = User.objects.create_user(
            email="notify-cache@test.local",
            password="testpass123",
        )

    def test_notifications_page_clears_unread_badge_cache(self) -> None:
        """После просмотра уведомлений бейдж обнуляется без перезагрузки кэша браузера."""
        from django.core.cache import cache

        from apps.users.context_processors import (
            UNREAD_NOTIFICATIONS_CACHE_KEY_PREFIX,
            unread_notifications,
        )
        from apps.users.models import Notification

        Notification.objects.create(
            user=self.user,
            message="Тестовое уведомление",
            is_read=False,
        )
        cache_key = f"{UNREAD_NOTIFICATIONS_CACHE_KEY_PREFIX}:{self.user.pk}"
        cache.set(cache_key, 5, timeout=30)

        self.client.force_login(self.user)
        response = self.client.get(reverse("notifications"), follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(cache.get(cache_key), 0)
        request = response.wsgi_request
        self.assertEqual(unread_notifications(request)["unread_notifications_count"], 0)


class ProfileMatchOrderingTestCase(TestCase):
    """Ближайший запланированный матч отображается первым в профиле."""

    def setUp(self) -> None:
        self.client = Client()
        self.user = User.objects.create_user(
            email="profile-order@test.local",
            password="testpass123",
        )
        self.player = Player.objects.create(user=self.user)
        self.opponent = Player.objects.create(
            user=User.objects.create_user(
                email="profile-order-op@test.local",
                password="testpass123",
            )
        )
        self.tournament = Tournament.objects.create(
            name="Круговой для сортировки",
            slug="profile-order-rr",
            city="Москва",
            start_date=date.today(),
            format="round_robin",
        )
        now = timezone.now()
        self.near_deadline = now + timedelta(days=7)
        self.far_deadline = now + timedelta(days=35)
        Match.objects.create(
            tournament=self.tournament,
            player1=self.player,
            player2=self.opponent,
            status=Match.MatchStatus.SCHEDULED,
            deadline=self.far_deadline,
            round_index=5,
        )
        Match.objects.create(
            tournament=self.tournament,
            player1=self.player,
            player2=self.opponent,
            status=Match.MatchStatus.SCHEDULED,
            deadline=self.near_deadline,
            round_index=1,
        )

    def test_profile_lists_nearest_scheduled_match_first(self) -> None:
        self.client.force_login(self.user)
        response = self.client.get(
            reverse("profile", kwargs={"pk": self.player.pk}),
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        near_label = timezone.localtime(self.near_deadline).strftime("%d.%m.%Y")
        far_label = timezone.localtime(self.far_deadline).strftime("%d.%m.%Y")
        self.assertLess(content.index(near_label), content.index(far_label))
