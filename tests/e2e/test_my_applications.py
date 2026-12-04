"""E2E: страница «Мои заявки» в личном кабинете.

Проверяет, что турниры без матчей и спарринговые заявки видны в одном
месте, а отмена записи доступна прямо со страницы.
"""

from datetime import date, timedelta

from django.test import Client, TestCase
from django.urls import reverse

from apps.sparring.models import SparringInvitation, SparringRequest
from apps.subscriptions.fancoin import TOURNAMENT_REGISTRATION_COST
from apps.tournaments.models import (
    TournamentRegistrationCoverage,
    TournamentStatus,
)
from tests.support.factories import make_player, make_subscription, make_tournament


class MyApplicationsPageTestCase(TestCase):
    """Личный кабинет показывает и позволяет отменить заявки."""

    def setUp(self) -> None:
        self.client = Client()
        self.player = make_player(email_suffix="apps-page")
        self.other = make_player(email_suffix="apps-other")
        self.tournament = make_tournament(
            slug="apps-cup",
            name="Кубок личного кабинета",
            start_date=date.today() + timedelta(days=30),
            status=TournamentStatus.UPCOMING,
        )
        self.tournament.participants.add(self.player)
        self.client.force_login(self.player.user)

    def test_page_requires_login(self) -> None:
        """Анонимного пользователя перенаправляют на вход."""
        self.client.logout()

        response = self.client.get(reverse("my_applications"), secure=True)

        self.assertEqual(response.status_code, 302)
        self.assertIn("/users/login/", response["Location"])

    def test_registered_tournament_without_matches_is_listed(self) -> None:
        """Турнир без сыгранных матчей всё равно виден в списке заявок."""
        response = self.client.get(reverse("my_applications"), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Кубок личного кабинета")
        self.assertContains(response, "Отменить запись")

    def test_cancel_confirmation_mentions_fancoin_refund(self) -> None:
        """Окно подтверждения показывает, сколько FANcoin вернётся."""
        make_subscription(self.player.user, fancoin_balance=10)
        TournamentRegistrationCoverage.objects.create(
            tournament=self.tournament,
            user=self.player.user,
            coverage_type=TournamentRegistrationCoverage.CoverageType.SUBSCRIPTION_SLOT,
        )

        response = self.client.get(reverse("my_applications"), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f"На ваш счёт вернётся {TOURNAMENT_REGISTRATION_COST} FANcoin (FT).",
        )
        self.assertContains(
            response,
            f"При отмене: {TOURNAMENT_REGISTRATION_COST} FANcoin",
        )
        self.assertContains(
            response,
            f'data-cancel-details="На ваш счёт вернётся '
            f"{TOURNAMENT_REGISTRATION_COST} FANcoin (FT).",
        )

    def test_cancel_confirmation_without_payments_says_no_refund(self) -> None:
        """Без оплаты окно подтверждения честно сообщает об отсутствии возвратов."""
        response = self.client.get(reverse("my_applications"), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "При отмене: без возвратов")

    def test_cancel_tournament_removes_registration(self) -> None:
        """POST отмены убирает игрока из турнира."""
        response = self.client.post(
            reverse(
                "my_application_cancel_tournament",
                kwargs={"slug": self.tournament.slug},
            ),
            secure=True,
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            self.tournament.participants.filter(pk=self.player.pk).exists()
        )

    def test_cancel_endpoint_rejects_get(self) -> None:
        """Отмена записи принимается только POST-запросом."""
        response = self.client.get(
            reverse(
                "my_application_cancel_tournament",
                kwargs={"slug": self.tournament.slug},
            ),
            secure=True,
        )

        self.assertEqual(response.status_code, 405)

    def test_sparring_request_and_invitation_are_listed(self) -> None:
        """Объявление и входящее приглашение видны во вкладке спаррингов."""
        SparringRequest.objects.create(
            player=self.player,
            city="Москва",
            description="Ищу спарринг по выходным",
        )
        SparringInvitation.objects.create(inviter=self.other, invitee=self.player)

        response = self.client.get(
            f"{reverse('my_applications')}?tab=sparring", secure=True
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ищу спарринг по выходным")
        self.assertContains(response, str(self.other))
        self.assertContains(response, "Входящие приглашения")
