"""Интеграционные тесты: самостоятельная отмена записи на турнир.

Проверяет сервис ``apps.tournaments.registration_cancel``: удаление
участника/пары, возврат FT, закрытие ожидаемых оплат и запреты.
"""

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase

from apps.clubs.models import ClubMember, ClubMemberStatus
from apps.subscriptions.fancoin import TOURNAMENT_REGISTRATION_COST
from apps.subscriptions.models import FancoinTransaction
from apps.tournaments.models import (
    TournamentOnsitePayment,
    TournamentRegistrationCoverage,
    TournamentStatus,
    TournamentTeam,
)
from apps.tournaments.registration_cancel import (
    cancel_player_registration,
    get_cancel_block_reason,
    get_registration_refund_preview,
    get_withdraw_block_reason,
)
from tests.support.factories import (
    make_club,
    make_player,
    make_subscription,
    make_tournament,
)


class CancelPlayerRegistrationTestCase(TestCase):
    """Отмена записи до старта: удаление, возвраты и запреты."""

    def setUp(self) -> None:
        self.player = make_player(email_suffix="cancel-main")
        self.subscription = make_subscription(
            self.player.user, fancoin_balance=10, tier_name="cancel-tier"
        )
        self.tournament = make_tournament(
            slug="cancel-cup",
            start_date=date.today() + timedelta(days=20),
            status=TournamentStatus.UPCOMING,
            entry_fee=700,
        )
        self.tournament.participants.add(self.player)
        TournamentRegistrationCoverage.objects.create(
            tournament=self.tournament,
            user=self.player.user,
            coverage_type=TournamentRegistrationCoverage.CoverageType.SUBSCRIPTION_SLOT,
        )

    def test_cancel_removes_participant_and_refunds_fancoin(self) -> None:
        """Отмена убирает игрока, возвращает FT и удаляет покрытие."""
        result = cancel_player_registration(self.tournament, self.player)

        self.assertTrue(result.ok)
        self.assertTrue(result.refunded_ft)
        self.assertFalse(
            self.tournament.participants.filter(pk=self.player.pk).exists()
        )
        self.assertFalse(
            self.tournament.registration_coverages.filter(
                user=self.player.user
            ).exists()
        )
        self.subscription.refresh_from_db()
        self.assertEqual(
            self.subscription.fancoin_balance, 10 + TOURNAMENT_REGISTRATION_COST
        )
        self.assertTrue(
            FancoinTransaction.objects.filter(
                user=self.player.user,
                reason=FancoinTransaction.Reason.TOURNAMENT_CANCEL,
            ).exists()
        )

    def test_cancel_closes_expected_onsite_payment(self) -> None:
        """Ожидаемый взнос на корте закрывается, а не остаётся активным."""
        payment = TournamentOnsitePayment.objects.create(
            tournament=self.tournament,
            user=self.player.user,
            amount=700,
        )

        result = cancel_player_registration(self.tournament, self.player)

        self.assertTrue(result.ok)
        payment.refresh_from_db()
        self.assertEqual(payment.status, TournamentOnsitePayment.Status.CANCELLED)

    def test_cancel_is_blocked_after_bracket_generated(self) -> None:
        """После формирования сетки запись не удаляется."""
        self.tournament.bracket_generated = True
        self.tournament.save(update_fields=["bracket_generated"])

        result = cancel_player_registration(self.tournament, self.player)

        self.assertFalse(result.ok)
        self.assertIn("сетки", result.message)
        self.assertTrue(self.tournament.participants.filter(pk=self.player.pk).exists())

    def test_cancel_is_blocked_after_start(self) -> None:
        """После наступления даты старта запись не удаляется."""
        self.tournament.start_date = date.today() - timedelta(days=1)
        self.tournament.save(update_fields=["start_date"])

        reason = get_cancel_block_reason(self.tournament, self.player)

        self.assertIsNotNone(reason)
        self.assertIn("начался", reason or "")

    def test_cancel_doubles_keeps_partner_registered(self) -> None:
        """При отмене первого игрока напарник остаётся в турнире один."""
        partner = make_player(email_suffix="cancel-partner")
        tournament = make_tournament(
            slug="cancel-doubles",
            start_date=date.today() + timedelta(days=20),
            variant="doubles",
        )
        team = TournamentTeam.objects.create(
            tournament=tournament, player1=self.player, player2=partner
        )

        result = cancel_player_registration(tournament, self.player)

        self.assertTrue(result.ok)
        team.refresh_from_db()
        self.assertEqual(team.player1_id, partner.pk)
        self.assertIsNone(team.player2_id)

    def test_withdraw_is_available_only_after_round_robin_start(self) -> None:
        """Снятие после старта доступно только в круговом турнире."""
        self.assertIsNotNone(get_withdraw_block_reason(self.tournament, self.player))
        self.tournament.format = "round_robin"
        self.tournament.bracket_generated = True
        self.tournament.status = TournamentStatus.ACTIVE
        self.tournament.save(update_fields=["format", "bracket_generated", "status"])

        self.assertIsNone(get_withdraw_block_reason(self.tournament, self.player))

    def test_refund_preview_shows_fancoin_for_subscription_slot(self) -> None:
        """Предпросмотр отмены показывает возврат FANcoin за слот подписки."""
        preview = get_registration_refund_preview(self.tournament, self.player)

        self.assertEqual(preview.fancoin, TOURNAMENT_REGISTRATION_COST)
        self.assertFalse(preview.restores_club_limit)
        self.assertIsNone(preview.balance_refund)
        self.assertIsNone(preview.manual_refund)

    def test_refund_preview_shows_manual_refund_without_club(self) -> None:
        """Онлайн-взнос без клуба требует заявки на ручной возврат."""
        with patch(
            "apps.tournaments.registration_cancel.get_online_entry_payment_amount",
            return_value=Decimal("700"),
        ):
            preview = get_registration_refund_preview(self.tournament, self.player)

        self.assertEqual(preview.manual_refund, Decimal("700"))
        self.assertIsNone(preview.balance_refund)

    def test_refund_preview_shows_balance_refund_for_club_member(self) -> None:
        """Онлайн-взнос участника клуба возвращается на баланс клуба."""
        club = make_club()
        ClubMember.objects.create(
            club=club,
            user=self.player.user,
            status=ClubMemberStatus.ACTIVE,
        )
        self.tournament.club = club
        self.tournament.save(update_fields=["club"])

        with patch(
            "apps.tournaments.registration_cancel.get_online_entry_payment_amount",
            return_value=Decimal("700"),
        ):
            preview = get_registration_refund_preview(self.tournament, self.player)

        self.assertEqual(preview.balance_refund, Decimal("700"))
        self.assertIsNone(preview.manual_refund)
