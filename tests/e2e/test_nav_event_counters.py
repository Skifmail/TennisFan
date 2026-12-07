"""E2E и unit-тесты счётчиков активных событий в навигации и «Моих заявках»."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.camps.models import Camp, CampApplication, CampPackage, CampSession
from apps.clubs.models import ClubMember, ClubMemberRole, ClubMemberStatus
from apps.sparring.models import (
    DoublesJoinRequest,
    DoublesJoinRequestStatus,
    DoublesMatchRequest,
    DoublesMatchRequestStatus,
    SparringInvitation,
    SparringRequest,
    SparringResponse,
)
from apps.tournaments.models import (
    Match,
    TournamentStatus,
    TournamentWithdrawal,
)
from apps.training.models import Coach, Training, TrainingEnrollment
from apps.users.context_processors import nav_event_counters
from apps.users.models import Notification
from apps.users.nav_counters import get_nav_event_counters
from tests.support.factories import make_club, make_player, make_tournament


class NavEventCountersTestCase(TestCase):
    """Проверка расчёта, отображения и жизненного цикла бейджей в шапке и «Моих заявках»."""

    def setUp(self) -> None:
        cache.clear()
        self.client = Client()
        self.factory = RequestFactory()
        self.player = make_player(
            email_suffix="nav-main",
            first_name="Иван",
            last_name="Петров",
        )
        self.opponent = make_player(email_suffix="nav-opp")
        self.partner = make_player(email_suffix="nav-partner")
        self.opponent_partner = make_player(email_suffix="nav-opp-partner")
        self.client.force_login(self.player.user)

    def _create_notification(
        self,
        *,
        is_read: bool = False,
        is_visible: bool = True,
        message: str = "Новое уведомление",
    ) -> Notification:
        return Notification.objects.create(
            user=self.player.user,
            message=message,
            is_read=is_read,
            is_visible=is_visible,
        )

    def test_anonymous_user_gets_zero_counters(self) -> None:
        """Анонимный пользователь получает нулевые счётчики."""
        request = self.factory.get("/")
        request.user = AnonymousUser()

        counters = nav_event_counters(request)["nav_event_counters"]

        self.assertEqual(counters.total, 0)
        self.assertEqual(counters.applications, 0)
        self.assertEqual(counters.matches, 0)
        self.assertEqual(counters.sparring_matches, 0)
        self.assertEqual(counters.notifications, 0)

    def test_total_and_dropdown_breakdown_match_user_scenario(self) -> None:
        """Суммарный счётчик на аватаре и разбивка по пунктам меню совпадают без двойного учёта."""
        # 3 активных турнира (предстоящие и идущий)
        t1 = make_tournament(
            slug="nav-t1",
            name="Турнир 1",
            start_date=date.today() + timedelta(days=5),
            status=TournamentStatus.UPCOMING,
        )
        t2 = make_tournament(
            slug="nav-t2",
            name="Турнир 2",
            start_date=date.today() + timedelta(days=10),
            status=TournamentStatus.ACTIVE,
        )
        t3 = make_tournament(
            slug="nav-t3",
            name="Турнир 3",
            start_date=date.today() + timedelta(days=15),
            status=TournamentStatus.GROUP_STAGE,
        )
        for tournament in (t1, t2, t3):
            tournament.participants.add(self.player)

        # Завершённый и отменённый турниры не должны учитываться
        t_done = make_tournament(
            slug="nav-t-done",
            name="Прошлый турнир",
            status=TournamentStatus.COMPLETED,
        )
        t_done.participants.add(self.player)
        t_cancelled = make_tournament(
            slug="nav-t-cancel",
            name="Отменённый турнир",
            status=TournamentStatus.CANCELLED,
        )
        t_cancelled.participants.add(self.player)

        # 2 активных спарринга (заявка + приглашение)
        SparringRequest.objects.create(
            player=self.player,
            city="Москва",
            description="Активный спарринг",
            status=SparringRequest.Status.ACTIVE,
        )
        SparringInvitation.objects.create(
            inviter=self.opponent,
            invitee=self.player,
            status=SparringInvitation.Status.PENDING,
        )
        # Закрытый спарринг не учитывается
        SparringRequest.objects.create(
            player=self.player,
            city="Москва",
            description="Закрытый спарринг",
            status=SparringRequest.Status.CLOSED,
        )

        # 4 активных матча: 3 турнирных + 1 личная встреча (спарринговый матч)
        for idx in range(3):
            Match.objects.create(
                tournament=t2,
                match_type=Match.MatchType.TOURNAMENT,
                player1=self.player,
                player2=self.opponent,
                status=(
                    Match.MatchStatus.IN_PROGRESS
                    if idx == 0
                    else Match.MatchStatus.SCHEDULED
                ),
            )
        Match.objects.create(
            tournament=None,
            match_type=Match.MatchType.SPARRING,
            player1=self.player,
            player2=self.opponent,
            status=Match.MatchStatus.SCHEDULED,
        )
        # Завершённый матч и матч клубного турнира не учитываются
        Match.objects.create(
            tournament=t2,
            match_type=Match.MatchType.TOURNAMENT,
            player1=self.player,
            player2=self.opponent,
            status=Match.MatchStatus.COMPLETED,
        )
        club = make_club(slug="nav-club-hidden")
        club_t = make_tournament(
            slug="nav-club-t",
            name="Клубный турнир",
            status=TournamentStatus.COMPLETED,
            club=club,
        )
        Match.objects.create(
            tournament=club_t,
            match_type=Match.MatchType.TOURNAMENT,
            player1=self.player,
            player2=self.opponent,
            status=Match.MatchStatus.SCHEDULED,
        )

        # Сбрасываем авто-уведомления сигналов создания матчей, чтобы контролировать ровно 2 непрочитанных
        Notification.objects.filter(user=self.player.user).delete()
        cache.clear()
        self._create_notification(message="Уведомление 1")
        self._create_notification(message="Уведомление 2")
        self._create_notification(is_read=True, message="Прочитано")
        self._create_notification(is_visible=False, message="Скрыто")

        response = self.client.get(reverse("my_applications"), secure=True)

        self.assertEqual(response.status_code, 200)
        counters = response.context["nav_event_counters"]
        self.assertEqual(counters.tournaments, 3)
        self.assertEqual(counters.sparrings, 2)
        self.assertEqual(counters.applications, 5)
        self.assertEqual(counters.matches, 3)
        self.assertEqual(counters.sparring_matches, 1)
        self.assertEqual(counters.all_matches, 4)
        self.assertEqual(counters.notifications, 2)
        self.assertEqual(counters.total, 11)

        # Проверяем HTML шапки и выпадающего меню (единый пункт «Мои матчи» без «Личные встречи»)
        self.assertContains(
            response,
            'data-nav-total-badge aria-label="Активных событий: 11">11</span>',
        )
        self.assertContains(
            response,
            '<span class="nav-event-badge" data-nav-badge="applications">5</span>',
        )
        self.assertContains(
            response,
            '<span class="nav-event-badge" data-nav-badge="matches">4</span>',
        )
        self.assertNotContains(response, 'data-nav-badge="sparring_matches"')
        self.assertNotContains(response, reverse("my_sparring_matches"))
        self.assertContains(
            response,
            '<span class="nav-event-badge" data-nav-badge="notifications">2</span>',
        )

        # Проверяем красные кружки на вкладках «Турниры» и «Спарринги» в «Моих заявках»
        self.assertContains(
            response,
            '<span class="my-apps__tab-count my-apps__tab-count--alert" data-tab-count="tournaments">3</span>',
        )
        self.assertContains(
            response,
            '<span class="my-apps__tab-count my-apps__tab-count--alert" data-tab-count="sparring">2</span>',
        )

    def test_zero_tab_counters_do_not_get_red_alert_class(self) -> None:
        """При нулевом числе активных заявок вкладки не подсвечиваются красным кружком."""
        response = self.client.get(reverse("my_applications"), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            '<span class="my-apps__tab-count" data-tab-count="tournaments">0</span>',
        )
        self.assertContains(
            response,
            '<span class="my-apps__tab-count" data-tab-count="sparring">0</span>',
        )
        self.assertNotContains(response, "data-nav-total-badge")

    def test_event_counters_persist_until_events_actually_finish(self) -> None:
        """Счётчики матчей, турниров и спаррингов не сбрасываются при просмотре и уменьшаются только после завершения."""
        tournament = make_tournament(
            slug="nav-persist-t",
            name="Долгий турнир",
            start_date=date.today() + timedelta(days=2),
            status=TournamentStatus.ACTIVE,
        )
        tournament.participants.add(self.player)
        match = Match.objects.create(
            tournament=tournament,
            match_type=Match.MatchType.TOURNAMENT,
            player1=self.player,
            player2=self.opponent,
            status=Match.MatchStatus.SCHEDULED,
        )
        sparring_req = SparringRequest.objects.create(
            player=self.player,
            city="Москва",
            description="Ищу партнёра",
            status=SparringRequest.Status.ACTIVE,
        )
        Notification.objects.filter(user=self.player.user).delete()
        cache.clear()

        # Просмотр разделов не сбрасывает счётчики событий
        for url_name in ("my_applications", "my_matches"):
            resp = self.client.get(reverse(url_name), secure=True)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.context["nav_event_counters"].total, 3)

        # Внесён результат матча -> счётчик матчей обнуляется
        match.status = Match.MatchStatus.COMPLETED
        match.save(update_fields=["status"])
        counters = get_nav_event_counters(self.player.user)
        self.assertEqual(counters.matches, 0)
        self.assertEqual(counters.total, 2)

        # Закрыта заявка на спарринг -> счётчик спаррингов обнуляется
        sparring_req.status = SparringRequest.Status.CLOSED
        sparring_req.save(update_fields=["status"])
        counters = get_nav_event_counters(self.player.user)
        self.assertEqual(counters.sparrings, 0)
        self.assertEqual(counters.applications, 1)
        self.assertEqual(counters.total, 1)

        # Игрок снялся с турнира -> счётчик турниров обнуляется
        TournamentWithdrawal.objects.create(
            tournament=tournament,
            player=self.player,
        )
        counters = get_nav_event_counters(self.player.user)
        self.assertEqual(counters.tournaments, 0)
        self.assertEqual(counters.total, 0)

    def test_notifications_decrease_immediately_when_read(self) -> None:
        """Открытие «Уведомлений» сразу убирает их из бейджа на аватаре и в выпадающем меню."""
        tournament = make_tournament(
            slug="nav-notif-t",
            name="Активный турнир",
            start_date=date.today() + timedelta(days=5),
            status=TournamentStatus.UPCOMING,
        )
        tournament.participants.add(self.player)
        self._create_notification(message="Первое")
        self._create_notification(message="Второе")

        before = self.client.get(reverse("my_applications"), secure=True)
        self.assertEqual(before.context["nav_event_counters"].notifications, 2)
        self.assertEqual(before.context["nav_event_counters"].total, 3)
        self.assertContains(
            before,
            'data-nav-total-badge aria-label="Активных событий: 3">3</span>',
        )
        self.assertContains(
            before,
            '<span class="nav-event-badge" data-nav-badge="notifications">2</span>',
        )

        # Открываем страницу уведомлений: они сразу помечаются прочитанными
        after = self.client.get(reverse("notifications"), secure=True)
        self.assertEqual(after.status_code, 200)
        self.assertEqual(after.context["nav_event_counters"].notifications, 0)
        self.assertEqual(after.context["nav_event_counters"].tournaments, 1)
        self.assertEqual(after.context["nav_event_counters"].total, 1)
        self.assertContains(
            after,
            'data-nav-total-badge aria-label="Активных событий: 1">1</span>',
        )
        self.assertNotContains(after, 'data-nav-badge="notifications"')

    def test_additional_event_categories_and_doubles_sparring_partner(self) -> None:
        """Тренировки, кемпы, приглашения в клубы, парные спарринги и отклики учитываются корректно."""
        # Тренировка (активная и завершённая)
        coach_user = make_player(email_suffix="nav-coach").user
        coach = Coach.objects.create(
            user=coach_user,
            name="Тренер Тест",
            slug="nav-coach-test",
            city="Москва",
            is_active=True,
        )
        training = Training.objects.create(
            title="Индивидуальная",
            slug="nav-training-1",
            description="Описание",
            city="Москва",
            coach=coach,
            is_active=True,
        )
        enrollment = TrainingEnrollment.objects.create(
            training=training,
            player=self.player,
            status=TrainingEnrollment.Status.CONFIRMED,
        )
        TrainingEnrollment.objects.create(
            training=training,
            player=self.player,
            status=TrainingEnrollment.Status.COMPLETED,
        )

        # Кемп (активная и отменённая заявки)
        camp = Camp.objects.create(
            title="Кемп Тест",
            slug="nav-camp-test",
            subtitle="Подзаголовок",
            description="Описание",
            is_published=True,
        )
        start = timezone.localdate() + timedelta(days=20)
        session = CampSession.objects.create(
            camp=camp,
            start_date=start,
            end_date=start + timedelta(days=5),
            city="Сочи",
            venue="Корт",
            capacity=10,
            terms="Условия",
        )
        package = CampPackage.objects.create(
            session=session,
            name="Базовый",
            description="Тренировки и корты",
            price=Decimal("30000"),
            currency="RUB",
        )
        camp_app = CampApplication.objects.create(
            submission_key=uuid.uuid4(),
            session=session,
            package=package,
            user=self.player.user,
            contact_name="Иван",
            email=self.player.user.email,
            phone="+79990000000",
            status=CampApplication.Status.NEW,
        )
        CampApplication.objects.create(
            submission_key=uuid.uuid4(),
            session=session,
            package=package,
            user=self.player.user,
            contact_name="Иван",
            email=self.player.user.email,
            phone="+79990000000",
            status=CampApplication.Status.CANCELLED,
        )

        # Приглашение в клуб
        club = make_club(slug="nav-invite-club")
        invite = ClubMember.objects.create(
            club=club,
            user=self.player.user,
            role=ClubMemberRole.PLAYER,
            status=ClubMemberStatus.INVITED,
        )

        # Парный спарринг (игрок — partner1) + отклик + командная заявка
        doubles_match = Match.objects.create(
            tournament=None,
            match_type=Match.MatchType.SPARRING,
            player1=self.partner,
            partner1=self.player,
            player2=self.opponent,
            partner2=self.opponent_partner,
            status=Match.MatchStatus.SCHEDULED,
        )
        other_sparring = SparringRequest.objects.create(
            player=self.opponent,
            city="Москва",
            status=SparringRequest.Status.ACTIVE,
        )
        SparringResponse.objects.create(
            sparring_request=other_sparring,
            respondent=self.player,
            status=SparringResponse.ResponseStatus.PENDING,
        )
        doubles_req = DoublesMatchRequest.objects.create(
            created_by=self.opponent,
            city="Москва",
            status=DoublesMatchRequestStatus.OPEN,
        )
        DoublesJoinRequest.objects.create(
            match_request=doubles_req,
            created_by=self.player,
            status=DoublesJoinRequestStatus.PENDING,
        )
        Notification.objects.filter(user=self.player.user).delete()
        cache.clear()

        response = self.client.get(
            reverse("my_sparring_matches"),
            secure=True,
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        # Парный спарринговый матч виден партнёру в секции спаррингов «Моих матчей»
        self.assertIn(
            doubles_match, list(response.context["sparring_section"]["matches"])
        )

        counters = response.context["nav_event_counters"]
        self.assertEqual(counters.trainings, 1)
        self.assertEqual(counters.camps, 1)
        self.assertEqual(counters.club_invitations, 1)
        self.assertEqual(counters.sparring_matches, 1)
        self.assertEqual(counters.all_matches, 1)
        self.assertEqual(counters.sparrings, 2)
        self.assertEqual(counters.total, 6)

        self.assertContains(
            response,
            '<span class="nav-event-badge" data-nav-badge="matches">1</span>',
        )

        self.assertContains(
            response,
            '<span class="nav-event-badge" data-nav-badge="trainings">1</span>',
        )
        self.assertContains(
            response,
            '<span class="nav-event-badge" data-nav-badge="camps">1</span>',
        )
        self.assertContains(
            response,
            '<span class="nav-event-badge" data-nav-badge="club_invitations">1</span>',
        )

        # Завершение/принятие снимает соответствующие счётчики
        enrollment.status = TrainingEnrollment.Status.COMPLETED
        enrollment.save(update_fields=["status"])
        camp_app.status = CampApplication.Status.COMPLETED
        camp_app.save(update_fields=["status"])
        invite.status = ClubMemberStatus.ACTIVE
        invite.save(update_fields=["status"])

        updated = get_nav_event_counters(self.player.user)
        self.assertEqual(updated.trainings, 0)
        self.assertEqual(updated.camps, 0)
        self.assertEqual(updated.club_invitations, 0)
        self.assertEqual(updated.total, 3)
