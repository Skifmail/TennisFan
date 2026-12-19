"""Интеграционные тесты: постоплата турниров и FANcoin."""

from datetime import date, timedelta
from unittest.mock import patch

from django.contrib import admin
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.subscriptions.fancoin import TOURNAMENT_REGISTRATION_COST
from apps.subscriptions.models import (
    FancoinTransaction,
    SubscriptionTier,
    UserSubscription,
)
from apps.tournaments.admin import TournamentAdmin
from apps.tournaments.cancel import cancel_tournament, reopen_tournament
from apps.tournaments.models import (
    Tournament,
    TournamentEntryPayment,
    TournamentOnsitePayment,
    TournamentPostpaymentCallLog,
    TournamentPostpaymentInvoice,
    TournamentRegistrationCoverage,
    TournamentStatus,
)
from apps.tournaments.postpayment import (
    _SUBSCRIPTION_SLOT_COVERAGE,
    _payment_url,
    admin_confirm_postpayment_participation,
    build_participant_payment_statuses,
    finalize_postpayment_window,
    get_pending_postpayment_users,
    is_postpayment_decision_required,
    mark_postpayment_call,
    mark_registration_covered,
    open_postpayment_window,
    phone_to_tel_href,
    resend_postpayment_payment_link,
    send_1h_reminders,
    settle_postpayment_with_available_fancoin,
    sync_postpayment_invoices_deadline,
    tournament_needs_fancoin_settlement,
    try_cover_registration_with_fancoin,
    try_settle_postpayment_for_user,
)
from apps.users.models import Notification, Player, SkillLevel, User


class TournamentPostpaymentServiceTestCase(TestCase):
    """Тесты сервиса постоплаты турнира."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(email="postpay@test.local", password="x")
        self.user2 = User.objects.create_user(email="postpay2@test.local", password="x")
        self.player = Player.objects.create(
            user=self.user, skill_level=SkillLevel.AMATEUR
        )
        self.player2 = Player.objects.create(
            user=self.user2, skill_level=SkillLevel.AMATEUR
        )
        self.tournament = Tournament.objects.create(
            name="Postpayment test",
            slug="postpayment-test",
            city="Москва",
            start_date=date.today(),
            format="single_elimination",
            entry_fee=1000,
            allow_postpayment=True,
            is_one_day=False,
            max_participants=32,
        )
        self.tournament.allowed_categories.create(category=SkillLevel.AMATEUR)
        self.tournament.participants.add(self.player, self.player2)

    def test_get_pending_postpayment_users_returns_uncovered_players(self) -> None:
        pending_users = get_pending_postpayment_users(self.tournament)
        self.assertEqual({u.id for u in pending_users}, {self.user.id, self.user2.id})

    def test_mark_registration_covered_excludes_user_from_pending(self) -> None:
        mark_registration_covered(
            self.tournament,
            self.user,
            _SUBSCRIPTION_SLOT_COVERAGE,
        )
        pending_users = get_pending_postpayment_users(self.tournament)
        self.assertEqual({u.id for u in pending_users}, {self.user2.id})

    def test_paid_invoice_excludes_user_from_pending(self) -> None:
        TournamentPostpaymentInvoice.objects.create(
            tournament=self.tournament,
            user=self.user2,
            amount=1000,
            due_at=timezone.now() + timedelta(hours=12),
            status=TournamentPostpaymentInvoice.Status.PAID,
        )
        pending_users = get_pending_postpayment_users(self.tournament)
        self.assertEqual({u.id for u in pending_users}, {self.user.id})

    def _create_subscription_with_fancoin(self, user: User, balance: int) -> None:
        tier = SubscriptionTier.objects.create(
            name=f"tier-{user.pk}",
            display_name="Test",
            fancoin_per_purchase=15,
            duration_days=30,
            is_visible=True,
            is_unlimited=False,
        )
        UserSubscription.objects.create(
            user=user,
            tier=tier,
            start_date=timezone.now(),
            end_date=timezone.now() + timedelta(days=30),
            fancoin_balance=balance,
            is_active=True,
        )

    def test_try_cover_registration_with_fancoin(self) -> None:
        self._create_subscription_with_fancoin(self.user, TOURNAMENT_REGISTRATION_COST)
        covered = try_cover_registration_with_fancoin(self.tournament, self.user)
        self.assertTrue(covered)
        self.assertTrue(
            self.tournament.registration_coverages.filter(user=self.user).exists()
        )
        pending_users = get_pending_postpayment_users(self.tournament)
        self.assertEqual({u.id for u in pending_users}, {self.user2.id})

    def test_open_postpayment_window_skips_payment_notification_when_fancoin_available(
        self,
    ) -> None:

        self._create_subscription_with_fancoin(self.user, TOURNAMENT_REGISTRATION_COST)
        with (
            patch(
                "apps.tournaments.postpayment._send_postpayment_opened_notification"
            ) as payment_notify_mock,
            patch(
                "apps.tournaments.postpayment._send_fancoin_settled_notification"
            ) as fancoin_notify_mock,
        ):
            created, fancoin_settled = open_postpayment_window(self.tournament)
        self.assertEqual(created, 1)
        self.assertEqual(fancoin_settled, 1)
        payment_notify_mock.assert_called_once()
        fancoin_notify_mock.assert_called_once()
        self.tournament.refresh_from_db()
        self.assertIsNotNone(self.tournament.postpayment_window_started_at)
        self.assertFalse(
            TournamentPostpaymentInvoice.objects.filter(
                tournament=self.tournament,
                user=self.user,
            ).exists()
        )

    def test_settle_postpayment_with_available_fancoin_cancels_pending_invoice(
        self,
    ) -> None:
        self.tournament.postpayment_window_started_at = timezone.now()
        self.tournament.save(update_fields=["postpayment_window_started_at"])
        due_at = timezone.now() + timedelta(hours=12)
        TournamentPostpaymentInvoice.objects.create(
            tournament=self.tournament,
            user=self.user,
            amount=1000,
            due_at=due_at,
            status=TournamentPostpaymentInvoice.Status.PENDING,
        )
        self._create_subscription_with_fancoin(self.user, TOURNAMENT_REGISTRATION_COST)
        settled = settle_postpayment_with_available_fancoin()
        self.assertEqual(settled, 1)
        invoice = TournamentPostpaymentInvoice.objects.get(
            tournament=self.tournament,
            user=self.user,
        )
        self.assertEqual(invoice.status, TournamentPostpaymentInvoice.Status.CANCELLED)
        self.assertTrue(
            self.tournament.registration_coverages.filter(user=self.user).exists()
        )
        sub = UserSubscription.objects.get(user=self.user)
        self.assertEqual(sub.fancoin_balance, 0)
        self.assertTrue(
            FancoinTransaction.objects.filter(
                user=self.user,
                reason=FancoinTransaction.Reason.TOURNAMENT_REGISTRATION,
                tournament=self.tournament,
            ).exists()
        )

    def test_settle_sends_notification_when_invoice_was_pending(self) -> None:

        self.tournament.postpayment_window_started_at = timezone.now()
        self.tournament.save(update_fields=["postpayment_window_started_at"])
        due_at = timezone.now() + timedelta(hours=12)
        TournamentPostpaymentInvoice.objects.create(
            tournament=self.tournament,
            user=self.user,
            amount=1000,
            due_at=due_at,
            status=TournamentPostpaymentInvoice.Status.PENDING,
        )
        self._create_subscription_with_fancoin(self.user, TOURNAMENT_REGISTRATION_COST)
        with (
            patch("apps.tournaments.postpayment.send_to_user_by_user") as tg_mock,
            patch(
                "apps.core.email_service.send_tournament_entry_fancoin_confirmed_email",
                return_value=True,
            ) as email_mock,
        ):
            settle_postpayment_with_available_fancoin()
        tg_mock.assert_called_once()
        email_mock.assert_called_once()
        self.assertTrue(email_mock.call_args.kwargs["had_payment_request"])

    def test_try_settle_postpayment_for_user_after_subscription_purchase(self) -> None:
        """Покупка подписки с FT сразу закрывает pending-инвойс постоплаты."""
        self.tournament.postpayment_window_started_at = timezone.now()
        self.tournament.save(update_fields=["postpayment_window_started_at"])
        TournamentPostpaymentInvoice.objects.create(
            tournament=self.tournament,
            user=self.user,
            amount=1000,
            due_at=timezone.now() + timedelta(hours=12),
            status=TournamentPostpaymentInvoice.Status.PENDING,
        )
        self._create_subscription_with_fancoin(self.user, 0)
        sub = UserSubscription.objects.get(user=self.user)
        sub.add_fancoin(TOURNAMENT_REGISTRATION_COST)
        invoice = TournamentPostpaymentInvoice.objects.get(
            tournament=self.tournament,
            user=self.user,
        )
        self.assertEqual(invoice.status, TournamentPostpaymentInvoice.Status.CANCELLED)
        self.assertTrue(
            self.tournament.registration_coverages.filter(user=self.user).exists()
        )

    def test_try_settle_postpayment_for_user_before_window_open(self) -> None:
        """FT списываются до открытия окна постоплаты, если баланс появился после регистрации."""
        self._create_subscription_with_fancoin(self.user, TOURNAMENT_REGISTRATION_COST)
        settled = try_settle_postpayment_for_user(self.user)
        self.assertEqual(settled, 1)
        self.assertTrue(
            self.tournament.registration_coverages.filter(user=self.user).exists()
        )
        pending_users = get_pending_postpayment_users(self.tournament)
        self.assertEqual({u.id for u in pending_users}, {self.user2.id})

    def test_settle_postpayment_with_available_fancoin_before_window_open(self) -> None:
        """Cron находит участников с FT до открытия окна постоплаты."""
        self._create_subscription_with_fancoin(self.user, TOURNAMENT_REGISTRATION_COST)
        settled = settle_postpayment_with_available_fancoin()
        self.assertEqual(settled, 1)
        self.assertTrue(
            self.tournament.registration_coverages.filter(user=self.user).exists()
        )

    def test_extending_deadline_hours_updates_invoice_due_at(self) -> None:
        """Продление окна постоплаты в турнире сдвигает due_at инвойсов."""
        started = timezone.now() - timedelta(hours=15)
        self.tournament.postpayment_window_started_at = started
        self.tournament.postpayment_deadline_hours = 12
        self.tournament.save(
            update_fields=[
                "postpayment_window_started_at",
                "postpayment_deadline_hours",
            ]
        )
        invoice = TournamentPostpaymentInvoice.objects.create(
            tournament=self.tournament,
            user=self.user,
            amount=1000,
            due_at=started + timedelta(hours=12),
            status=TournamentPostpaymentInvoice.Status.PENDING,
        )
        self.tournament.postpayment_deadline_hours = 24
        self.tournament.save(update_fields=["postpayment_deadline_hours"])
        invoice.refresh_from_db()
        self.assertEqual(invoice.due_at, started + timedelta(hours=24))
        self.assertGreater(invoice.due_at, timezone.now())

    def test_sync_reopens_expired_invoice_when_window_extended(self) -> None:
        """При продлении окна EXPIRED-инвойс участника снова становится PENDING."""
        started = timezone.now() - timedelta(hours=15)
        self.tournament.postpayment_window_started_at = started
        self.tournament.postpayment_deadline_hours = 24
        self.tournament.save(
            update_fields=[
                "postpayment_window_started_at",
                "postpayment_deadline_hours",
            ]
        )
        invoice = TournamentPostpaymentInvoice.objects.create(
            tournament=self.tournament,
            user=self.user,
            amount=1000,
            due_at=started + timedelta(hours=12),
            status=TournamentPostpaymentInvoice.Status.EXPIRED,
        )
        updated = sync_postpayment_invoices_deadline(self.tournament)
        self.assertEqual(updated, 1)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, TournamentPostpaymentInvoice.Status.PENDING)
        self.assertEqual(invoice.due_at, started + timedelta(hours=24))

    def test_payment_url_is_absolute(self) -> None:
        """Ссылка на оплату постоплаты должна быть абсолютной."""
        url = _payment_url(self.tournament, 42)
        self.assertTrue(url.startswith("http"))
        self.assertIn("invoice=42", url)
        self.assertIn(str(self.tournament.id), url)

    def test_phone_to_tel_href_normalizes_russian_numbers(self) -> None:
        """Телефон нормализуется в tel:+7… для ссылки звонка."""
        self.assertEqual(phone_to_tel_href("+7 (900) 123-45-67"), "tel:+79001234567")
        self.assertEqual(phone_to_tel_href("89001234567"), "tel:+79001234567")
        self.assertEqual(phone_to_tel_href(""), "")

    def test_mark_postpayment_call_and_status_row(self) -> None:
        """Отметка звонка сохраняется и попадает в статус участника."""
        self.user.phone = "+79001112233"
        self.user.save(update_fields=["phone"])
        log = mark_postpayment_call(self.tournament, self.user, called_by=self.user)
        self.assertIsInstance(log, TournamentPostpaymentCallLog)
        rows = {
            row.user_id: row
            for row in build_participant_payment_statuses(self.tournament)
        }
        self.assertEqual(rows[self.user.id].phone, "+79001112233")
        self.assertIsNotNone(rows[self.user.id].called_at)
        self.assertIsNone(rows[self.user2.id].called_at)

    def test_admin_confirm_postpayment_participation_cancels_invoice(self) -> None:
        """Ручное подтверждение админом покрывает участие и отменяет инвойс."""
        self.tournament.postpayment_window_started_at = timezone.now()
        self.tournament.save(update_fields=["postpayment_window_started_at"])
        TournamentPostpaymentInvoice.objects.create(
            tournament=self.tournament,
            user=self.user,
            amount=500,
            due_at=timezone.now() + timedelta(hours=12),
            status=TournamentPostpaymentInvoice.Status.PENDING,
        )
        ok = admin_confirm_postpayment_participation(self.tournament, self.user)
        self.assertTrue(ok)
        coverage = TournamentRegistrationCoverage.objects.get(
            tournament=self.tournament,
            user=self.user,
        )
        self.assertEqual(
            coverage.coverage_type,
            TournamentRegistrationCoverage.CoverageType.ADMIN_GRANTED,
        )
        invoice = TournamentPostpaymentInvoice.objects.get(
            tournament=self.tournament,
            user=self.user,
        )
        self.assertEqual(invoice.status, TournamentPostpaymentInvoice.Status.CANCELLED)
        rows = {
            row.user_id: row
            for row in build_participant_payment_statuses(self.tournament)
        }
        self.assertEqual(rows[self.user.id].status, "Выдано администратором")
        self.assertEqual(rows[self.user.id].status_tone, "success")

    def test_resend_postpayment_payment_link(self) -> None:
        """Повторная отправка ссылки работает только для PENDING-инвойса."""
        self.tournament.postpayment_window_started_at = timezone.now()
        self.tournament.save(update_fields=["postpayment_window_started_at"])
        invoice = TournamentPostpaymentInvoice.objects.create(
            tournament=self.tournament,
            user=self.user,
            amount=500,
            due_at=timezone.now() + timedelta(hours=12),
            status=TournamentPostpaymentInvoice.Status.PENDING,
        )
        with (
            patch("apps.tournaments.postpayment.send_to_user_by_user") as send_mock,
            patch(
                "apps.core.email_service.send_tournament_postpayment_resend_email",
                return_value=True,
            ) as email_mock,
        ):
            ok, msg = resend_postpayment_payment_link(self.tournament, self.user)
        self.assertTrue(ok)
        self.assertIn("повторно", msg.lower())
        send_mock.assert_called_once()
        self.assertTrue(send_mock.call_args.kwargs.get("skip_email"))
        email_mock.assert_called_once()
        self.assertTrue(
            Notification.objects.filter(
                user=self.user,
                url=_payment_url(self.tournament, invoice.id),
            ).exists()
        )
        invoice.refresh_from_db()
        self.assertIsNotNone(invoice.payment_link_resent_at)
        rows = {
            row.user_id: row
            for row in build_participant_payment_statuses(self.tournament)
        }
        self.assertIsNotNone(rows[self.user.id].link_resent_at)
        self.assertIn("отправлено:", rows[self.user.id].details)
        ok_fail, _ = resend_postpayment_payment_link(self.tournament, self.user2)
        self.assertFalse(ok_fail)

    def test_finalize_postpayment_regenerates_when_flag_without_matches(self) -> None:

        self.tournament.bracket_generated = True
        self.tournament.postpayment_window_started_at = timezone.now()
        self.tournament.save(
            update_fields=["bracket_generated", "postpayment_window_started_at"]
        )
        mark_registration_covered(
            self.tournament,
            self.user,
            _SUBSCRIPTION_SLOT_COVERAGE,
        )
        mark_registration_covered(
            self.tournament,
            self.user2,
            _SUBSCRIPTION_SLOT_COVERAGE,
        )
        with patch(
            "apps.tournaments.postpayment._generate_after_postpayment",
            return_value=(True, "Сетка сформирована: 15 матчей"),
        ) as generate_mock:
            ok, msg = finalize_postpayment_window(self.tournament)
        self.assertTrue(ok)
        generate_mock.assert_called_once()
        self.assertIn("15 матчей", msg)

    def test_tournament_needs_fancoin_settlement_with_bracket_and_pending_invoice(
        self,
    ) -> None:
        self.tournament.bracket_generated = True
        self.tournament.postpayment_window_started_at = timezone.now()
        self.tournament.save(
            update_fields=["bracket_generated", "postpayment_window_started_at"]
        )
        TournamentPostpaymentInvoice.objects.create(
            tournament=self.tournament,
            user=self.user,
            amount=1000,
            due_at=timezone.now() + timedelta(hours=12),
            status=TournamentPostpaymentInvoice.Status.PENDING,
        )
        self.assertTrue(tournament_needs_fancoin_settlement(self.tournament))

    def test_build_participant_payment_statuses(self) -> None:
        mark_registration_covered(
            self.tournament,
            self.user,
            _SUBSCRIPTION_SLOT_COVERAGE,
        )
        TournamentPostpaymentInvoice.objects.create(
            tournament=self.tournament,
            user=self.user2,
            amount=1000,
            due_at=timezone.now() + timedelta(hours=12),
            status=TournamentPostpaymentInvoice.Status.PENDING,
        )
        rows = {
            row.user_id: row
            for row in build_participant_payment_statuses(self.tournament)
        }
        self.assertIn("FT", rows[self.user.id].status)
        self.assertEqual(rows[self.user.id].player_id, self.player.pk)
        self.assertEqual(rows[self.user.id].status_tone, "success")
        self.assertEqual(rows[self.user2.id].status, "Ожидает оплату (₽)")
        self.assertEqual(rows[self.user2.id].status_tone, "danger")
        self.assertIn("уведомление", rows[self.user2.id].details)

    def test_admin_payment_card_links_to_player_profile(self) -> None:
        """Карточка оплаты ведёт в профиль игрока внутри админ-панели."""
        tournament_admin = TournamentAdmin(Tournament, admin.site)

        html = tournament_admin.participant_payment_status_display(self.tournament)
        profile_url = reverse("admin:users_player_change", args=[self.player.pk])

        self.assertIn(f'href="{profile_url}"', html)
        self.assertIn("В профиль →", html)

    def test_cron_expired_deadline_does_not_remove_or_cancel_and_notifies_admin_once(
        self,
    ) -> None:
        """По истечении дедлайна cron не удаляет игроков, не отменяет турнир и уведомляет админа один раз."""
        self.tournament.min_participants = 4
        self.tournament.save(update_fields=["min_participants"])
        with (
            patch("apps.tournaments.postpayment.send_to_user_by_user"),
            patch(
                "apps.tournaments.postpayment.notify_tournament_postpayment_window_opened"
            ),
            patch("apps.core.email_service.send_tournament_postpayment_opened_email"),
        ):
            open_postpayment_window(self.tournament, force=True)
        self.tournament.postpayment_window_started_at = timezone.now() - timedelta(
            hours=13
        )
        self.tournament.save(update_fields=["postpayment_window_started_at"])
        self.tournament.postpayment_invoices.update(
            due_at=timezone.now() - timedelta(hours=1)
        )
        TournamentEntryPayment.objects.create(
            tournament=self.tournament, user=self.user
        )
        self.tournament.postpayment_invoices.filter(user=self.user).update(
            status=TournamentPostpaymentInvoice.Status.PAID
        )

        with patch(
            "apps.tournaments.postpayment.notify_tournament_postpayment_decision_required"
        ) as notify_mock:
            with self.captureOnCommitCallbacks(execute=True):
                call_command("process_tournament_postpayment_window")
            with self.captureOnCommitCallbacks(execute=True):
                call_command("process_tournament_postpayment_window")

        notify_mock.assert_called_once()
        self.tournament.refresh_from_db()
        self.assertEqual(self.tournament.status, TournamentStatus.UPCOMING)
        self.assertFalse(self.tournament.bracket_generated)
        self.assertEqual(self.tournament.participants.count(), 2)
        self.assertIsNotNone(self.tournament.postpayment_decision_required_at)
        self.assertTrue(is_postpayment_decision_required(self.tournament))
        unpaid_invoice = self.tournament.postpayment_invoices.get(user=self.user2)
        self.assertEqual(
            unpaid_invoice.status, TournamentPostpaymentInvoice.Status.PENDING
        )

    def test_cancel_tournament_preserves_postpayment_window_started_at_until_reopen(
        self,
    ) -> None:
        """Отмена турнира не обнуляет postpayment_window_started_at; сброс только при reopen."""
        with (
            patch("apps.tournaments.postpayment.send_to_user_by_user"),
            patch(
                "apps.tournaments.postpayment.notify_tournament_postpayment_window_opened"
            ),
            patch("apps.core.email_service.send_tournament_postpayment_opened_email"),
        ):
            open_postpayment_window(self.tournament, force=True)
        started_at = self.tournament.postpayment_window_started_at
        self.assertIsNotNone(started_at)

        with patch("apps.tournaments.cancel.send_to_user_by_user"):
            cancel_tournament(self.tournament)
        self.tournament.refresh_from_db()
        self.assertEqual(self.tournament.status, TournamentStatus.CANCELLED)
        self.assertEqual(self.tournament.postpayment_window_started_at, started_at)

        new_deadline = timezone.now() + timedelta(days=2)
        reopen_tournament(
            self.tournament,
            start_date=(new_deadline + timedelta(days=1)).date(),
            registration_deadline=new_deadline,
        )
        self.tournament.refresh_from_db()
        self.assertEqual(self.tournament.status, TournamentStatus.UPCOMING)
        self.assertIsNone(self.tournament.postpayment_window_started_at)
        self.assertIsNone(self.tournament.postpayment_decision_required_at)

    def test_postpayment_emails_include_onsite_link_only_when_allowed(self) -> None:
        """Ссылку на оплату на корте получают письма только при allow_onsite_payment=True."""
        self.tournament.allow_onsite_payment = True
        self.tournament.save(update_fields=["allow_onsite_payment"])
        with (
            patch("apps.tournaments.postpayment.send_to_user_by_user"),
            patch(
                "apps.tournaments.postpayment.notify_tournament_postpayment_window_opened"
            ),
            patch(
                "apps.core.email_service.send_tournament_postpayment_opened_email",
                return_value=True,
            ) as open_email,
        ):
            open_postpayment_window(self.tournament)
        self.assertTrue(
            open_email.call_args.kwargs["onsite_url"].endswith(
                f"{reverse('tournament_postpayment_onsite', kwargs={'slug': self.tournament.slug})}"
                f"?invoice={self.tournament.postpayment_invoices.get(user=open_email.call_args.args[0]).id}"
            )
        )

        invoice = self.tournament.postpayment_invoices.get(user=self.user)
        invoice.due_at = timezone.now() + timedelta(minutes=30)
        invoice.save(update_fields=["due_at"])
        with (
            patch("apps.tournaments.postpayment.send_to_user_by_user"),
            patch(
                "apps.core.email_service.send_tournament_postpayment_1h_reminder_email",
                return_value=True,
            ) as rem_email,
        ):
            send_1h_reminders()
        self.assertIn("/postpayment/onsite/", rem_email.call_args.kwargs["onsite_url"])

        self.tournament.allow_onsite_payment = False
        self.tournament.save(update_fields=["allow_onsite_payment"])
        with (
            patch("apps.tournaments.postpayment.send_to_user_by_user"),
            patch(
                "apps.core.email_service.send_tournament_postpayment_resend_email",
                return_value=True,
            ) as resend_email,
        ):
            ok, _ = resend_postpayment_payment_link(self.tournament, self.user)
        self.assertTrue(ok)
        self.assertEqual(resend_email.call_args.kwargs["onsite_url"], "")

    def test_postpayment_onsite_switch_requires_auth_confirm_post_and_auto_starts_when_last(
        self,
    ) -> None:
        """Переключение на оплату на корте: GET не меняет БД, POST переводит в EXPECTED и при 100% закрытии запускает сетку."""
        self.tournament.allow_onsite_payment = True
        self.tournament.save(update_fields=["allow_onsite_payment"])
        with (
            patch("apps.tournaments.postpayment.send_to_user_by_user"),
            patch(
                "apps.tournaments.postpayment.notify_tournament_postpayment_window_opened"
            ),
            patch("apps.core.email_service.send_tournament_postpayment_opened_email"),
        ):
            open_postpayment_window(self.tournament, force=True)

        # Первый игрок уже оплатил
        TournamentEntryPayment.objects.create(
            tournament=self.tournament, user=self.user
        )
        self.tournament.postpayment_invoices.filter(user=self.user).update(
            status=TournamentPostpaymentInvoice.Status.PAID
        )
        inv2 = self.tournament.postpayment_invoices.get(user=self.user2)
        switch_url = reverse(
            "tournament_postpayment_onsite", kwargs={"slug": self.tournament.slug}
        )

        # Без авторизации — редирект на логин
        anon_resp = self.client.get(f"{switch_url}?invoice={inv2.pk}", secure=True)
        self.assertEqual(anon_resp.status_code, 302)
        self.assertIn("/login", anon_resp["Location"])

        # С авторизацией GET показывает страницу подтверждения и не меняет состояние
        self.client.force_login(self.user2)
        get_resp = self.client.get(f"{switch_url}?invoice={inv2.pk}", secure=True)
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, "Подтвердить оплату на корте")
        inv2.refresh_from_db()
        self.assertEqual(inv2.status, TournamentPostpaymentInvoice.Status.PENDING)
        self.assertFalse(
            TournamentOnsitePayment.objects.filter(
                tournament=self.tournament, user=self.user2
            ).exists()
        )

        # На странице турнира и в «Моих заявках» отображается кнопка «Оплатить на корте»
        detail_resp = self.client.get(
            reverse("tournament_detail", kwargs={"slug": self.tournament.slug}),
            secure=True,
        )
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, "Оплатить на корте")
        apps_resp = self.client.get(reverse("my_applications"), secure=True)
        self.assertEqual(apps_resp.status_code, 200)
        self.assertContains(apps_resp, "Оплатить на корте")

        # POST переключает на EXPECTED, отменяет онлайн-инвойс и (т.к. все закрыты) запускает турнир
        with (
            patch("apps.tournaments.postpayment.send_to_user_by_user"),
            patch("apps.tournaments.views._tournament_manual_generate") as gen_mock,
        ):
            gen_mock.return_value = (True, "Сетка сформирована", 1)
            post_resp = self.client.post(
                switch_url, {"invoice": str(inv2.pk)}, secure=True
            )
        self.assertEqual(post_resp.status_code, 302)
        inv2.refresh_from_db()
        self.assertEqual(inv2.status, TournamentPostpaymentInvoice.Status.CANCELLED)
        onsite = TournamentOnsitePayment.objects.get(
            tournament=self.tournament, user=self.user2
        )
        self.assertEqual(onsite.status, TournamentOnsitePayment.Status.EXPECTED)
        self.assertEqual(onsite.amount, inv2.amount)
        gen_mock.assert_called_once()

    def test_postpayment_onsite_switch_rejected_when_disabled_or_already_paid(
        self,
    ) -> None:
        """Нельзя переключиться на оплату на корте, если она выключена или взнос уже оплачен."""
        self.tournament.allow_onsite_payment = False
        self.tournament.save(update_fields=["allow_onsite_payment"])
        with (
            patch("apps.tournaments.postpayment.send_to_user_by_user"),
            patch(
                "apps.tournaments.postpayment.notify_tournament_postpayment_window_opened"
            ),
            patch("apps.core.email_service.send_tournament_postpayment_opened_email"),
        ):
            open_postpayment_window(self.tournament, force=True)
        inv = self.tournament.postpayment_invoices.get(user=self.user)
        switch_url = reverse(
            "tournament_postpayment_onsite", kwargs={"slug": self.tournament.slug}
        )
        self.client.force_login(self.user)
        resp = self.client.post(switch_url, {"invoice": str(inv.pk)}, secure=True)
        self.assertEqual(resp.status_code, 302)
        inv.refresh_from_db()
        self.assertEqual(inv.status, TournamentPostpaymentInvoice.Status.PENDING)
        self.assertFalse(TournamentOnsitePayment.objects.exists())

        # Включаем оплату на корте, но взнос уже оплачен
        self.tournament.allow_onsite_payment = True
        self.tournament.save(update_fields=["allow_onsite_payment"])
        TournamentEntryPayment.objects.create(
            tournament=self.tournament, user=self.user
        )
        resp2 = self.client.post(switch_url, {"invoice": str(inv.pk)}, secure=True)
        self.assertEqual(resp2.status_code, 302)
        self.assertFalse(TournamentOnsitePayment.objects.exists())

    def test_manage_page_shows_decision_banner_and_allows_start_with_current_roster(
        self,
    ) -> None:
        """На manage.html показывается баннер решения и работает запуск с текущим составом ниже минимума."""
        staff = User.objects.create_user(
            email="staff-postpay@test.local", password="x", is_staff=True
        )
        self.tournament.min_participants = 4
        self.tournament.allow_onsite_payment = True
        self.tournament.save(update_fields=["min_participants", "allow_onsite_payment"])
        with (
            patch("apps.tournaments.postpayment.send_to_user_by_user"),
            patch(
                "apps.tournaments.postpayment.notify_tournament_postpayment_window_opened"
            ),
            patch("apps.core.email_service.send_tournament_postpayment_opened_email"),
        ):
            open_postpayment_window(self.tournament, force=True)
        self.tournament.postpayment_window_started_at = timezone.now() - timedelta(
            hours=13
        )
        self.tournament.save(update_fields=["postpayment_window_started_at"])
        self.tournament.postpayment_invoices.update(
            due_at=timezone.now() - timedelta(hours=1)
        )

        self.client.force_login(staff)
        manage_url = reverse("tournament_manage", kwargs={"slug": self.tournament.slug})
        resp = self.client.get(manage_url, secure=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(
            resp, "Срок постоплаты истёк — требуется решение организатора"
        )
        self.assertContains(resp, "Запустить турнир с текущим составом")
        self.assertContains(resp, "Исключить")
        self.assertContains(resp, "ниже минимума (4)")

        # Админ явно запускает турнир с текущим составом (даже при неоплативших и ниже минимума)
        gen_url = reverse(
            "tournament_manage_generate_bracket",
            kwargs={"slug": self.tournament.slug},
        )
        with patch("apps.tournaments.views._tournament_manual_generate") as gen_mock:
            gen_mock.return_value = (True, "Сетка сформирована", 1)
            post_resp = self.client.post(gen_url, {"allow_unpaid": "1"}, secure=True)
        self.assertEqual(post_resp.status_code, 302)
        gen_mock.assert_called_once()
        # Неоплаченные счета после старта отменяются
        self.assertEqual(
            self.tournament.postpayment_invoices.filter(
                status=TournamentPostpaymentInvoice.Status.CANCELLED
            ).count(),
            2,
        )
