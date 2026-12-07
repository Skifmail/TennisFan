"""Нестандартный счёт по договорённости и тай-брейк до семи очков."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

from django.forms.models import model_to_dict
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.tournaments.admin import SparringMatchAdminForm
from apps.tournaments.models import (
    Match,
    MatchResultProposal,
    TournamentDuration,
    TournamentFormat,
)
from apps.tournaments.proposal_service import (
    ProposalValidationError,
    submit_match_result,
    validate_proposal_score_consistency,
)
from apps.tournaments.score_validation import validate_match_score
from tests.support.factories import make_player, make_tournament


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"])
class NonstandardScoreTests(TestCase):
    """Валидация и внесение неполного счёта на странице матча."""

    def setUp(self) -> None:
        self.tournament = make_tournament(
            slug="nonstandard-score",
            format=TournamentFormat.SINGLE_ELIMINATION,
            duration=TournamentDuration.MULTI_DAY,
        )
        self.player1 = make_player(email_suffix="nonstandard-1")
        self.player2 = make_player(email_suffix="nonstandard-2")
        self.match = self._make_match(self.tournament)

    def _make_match(self, tournament: Any) -> Match:
        """Создать запланированный матч в заданном турнире."""
        return Match.objects.create(
            tournament=tournament,
            player1=self.player1,
            player2=self.player2,
            status=Match.MatchStatus.SCHEDULED,
            deadline=timezone.now() + timedelta(days=3),
            scheduled_datetime=timezone.now() + timedelta(days=1),
        )

    def _make_sparring_match(self) -> Match:
        """Создать запланированную личную встречу без турнира."""
        return Match.objects.create(
            match_type=Match.MatchType.SPARRING,
            player1=self.player1,
            player2=self.player2,
            status=Match.MatchStatus.SCHEDULED,
            scheduled_datetime=timezone.now() + timedelta(days=1),
        )

    def test_short_deciding_tiebreak_is_a_finished_set(self) -> None:
        """Третий сет — тай-брейк до семи очков."""
        validate_match_score(self.match, ((6, 4), (3, 6), (7, 5)))
        validate_match_score(self.match, ((6, 4), (3, 6), (8, 6)))

    def test_incomplete_score_needs_explicit_agreement(self) -> None:
        """Недоигранный счёт обычной валидацией не принимается."""
        with self.assertRaises(ProposalValidationError):
            validate_match_score(self.match, ((6, 1), (3, 1), (None, None)))
        validate_match_score(
            self.match,
            ((6, 1), (3, 1), (None, None)),
            allow_nonstandard=True,
        )

    def test_nonstandard_validation_keeps_score_structure(self) -> None:
        """Договорённость не отменяет порядок сетов и требование геймов."""
        cases: tuple[tuple[tuple[int | None, int | None], ...], ...] = (
            ((None, None), (6, 1)),
            ((6, 1), (None, 3)),
            ((0, 0), (None, None)),
            ((6, 1), (3, 1), (2, 2), (1, 0)),
        )
        for scores in cases:
            with self.subTest(scores=scores):
                with self.assertRaises(ProposalValidationError):
                    validate_match_score(self.match, scores, allow_nonstandard=True)

    def test_explicit_winner_wins_over_incomplete_score(self) -> None:
        """Победитель нестандартного матча берётся из выбранного поля."""
        with patch(
            "apps.tournaments.proposal_service.notify_participants_match_result_confirmed"
        ):
            proposal = submit_match_result(
                self.match.pk,
                self.player2,
                result=Match.ResultChoice.WIN,
                player1_set1=6,
                player2_set1=1,
                player1_set2=3,
                player2_set2=5,
                allow_nonstandard=True,
                explicit_result=Match.ResultChoice.WIN,
            )

        self.assertTrue(proposal.is_nonstandard_score)
        self.match.refresh_from_db()
        self.assertEqual(self.match.winner_id, self.player2.pk)
        self.assertEqual(self.match.status, Match.MatchStatus.COMPLETED)
        self.assertEqual(
            (
                self.match.player1_set1,
                self.match.player2_set1,
                self.match.player1_set2,
                self.match.player2_set2,
            ),
            (6, 1, 3, 5),
        )

    def test_nonstandard_requires_explicit_winner(self) -> None:
        """Без выбранного победителя заявка не сохраняется."""
        with self.assertRaises(ProposalValidationError):
            submit_match_result(
                self.match.pk,
                self.player1,
                result=Match.ResultChoice.WIN,
                player1_set1=6,
                player2_set1=1,
                player1_set2=3,
                player2_set2=1,
                allow_nonstandard=True,
                explicit_result=None,
            )
        self.assertFalse(MatchResultProposal.objects.filter(match=self.match).exists())

    def test_nonstandard_is_forbidden_for_round_robin_and_one_day(self) -> None:
        """Круговой и однодневный турниры сохраняют полный формат матча."""
        tournaments = (
            make_tournament(
                slug="nonstandard-rr",
                format=TournamentFormat.ROUND_ROBIN,
            ),
            make_tournament(
                slug="nonstandard-one-day",
                duration=TournamentDuration.SINGLE_DAY,
            ),
        )
        for tournament in tournaments:
            with self.subTest(tournament=tournament.slug):
                match = self._make_match(tournament)
                with self.assertRaises(ProposalValidationError):
                    submit_match_result(
                        match.pk,
                        self.player1,
                        result=Match.ResultChoice.WIN,
                        player1_set1=6,
                        player2_set1=1,
                        player1_set2=3,
                        player2_set2=1,
                        allow_nonstandard=True,
                        explicit_result=Match.ResultChoice.WIN,
                    )
                self.assertFalse(
                    MatchResultProposal.objects.filter(match=match).exists()
                )

    def test_proposal_validation_keeps_nonstandard_flag(self) -> None:
        """Сохранённая заявка с нестандартным счётом проходит проверку."""
        proposal = MatchResultProposal.objects.create(
            match=self.match,
            proposer=self.player1,
            result=Match.ResultChoice.WIN,
            player1_set1=6,
            player2_set1=1,
            player1_set2=3,
            player2_set2=1,
            is_nonstandard_score=True,
        )
        validate_proposal_score_consistency(proposal)

    def test_view_accepts_nonstandard_checkbox(self) -> None:
        """Форма на странице матча передаёт флаг и выбранного победителя."""
        self.client.force_login(self.player2.user)
        with patch(
            "apps.tournaments.proposal_service.notify_participants_match_result_confirmed"
        ):
            response = self.client.post(
                reverse("propose_result", args=[self.match.pk]),
                {
                    "result": Match.ResultChoice.WIN,
                    "nonstandard": "on",
                    "p1s1": "6",
                    "p2s1": "1",
                    "p1s2": "3",
                    "p2s2": "5",
                },
            )
        self.assertEqual(response.status_code, 302)
        self.match.refresh_from_db()
        self.assertEqual(self.match.winner_id, self.player2.pk)
        self.assertTrue(self.match.is_nonstandard_score)

    def test_sparring_nonstandard_score_uses_explicit_winner(self) -> None:
        """Недоигранный счёт спарринга завершается выбранным участником."""
        match = self._make_sparring_match()
        with patch(
            "apps.tournaments.proposal_service.notify_participants_match_result_confirmed"
        ):
            proposal = submit_match_result(
                match.pk,
                self.player1,
                result=Match.ResultChoice.WIN,
                player1_set1=6,
                player2_set1=1,
                player1_set2=3,
                player2_set2=5,
                allow_nonstandard=True,
                explicit_result=Match.ResultChoice.WIN,
            )

        self.assertTrue(proposal.is_nonstandard_score)
        match.refresh_from_db()
        self.assertEqual(match.winner_id, self.player1.pk)
        self.assertEqual(match.status, Match.MatchStatus.COMPLETED)
        self.assertEqual(
            (
                match.player1_set1,
                match.player2_set1,
                match.player1_set2,
                match.player2_set2,
            ),
            (6, 1, 3, 5),
        )

    def test_sparring_standard_score_still_derives_winner(self) -> None:
        """Обычный спарринг без договорённости не получает метку нестандартного."""
        match = self._make_sparring_match()
        with patch(
            "apps.tournaments.proposal_service.notify_participants_match_result_confirmed"
        ):
            proposal = submit_match_result(
                match.pk,
                self.player2,
                result=Match.ResultChoice.WIN,
                player1_set1=4,
                player2_set1=6,
                player1_set2=2,
                player2_set2=6,
            )

        self.assertFalse(proposal.is_nonstandard_score)
        match.refresh_from_db()
        self.assertEqual(match.winner_id, self.player2.pk)
        self.assertFalse(match.is_nonstandard_score)

    def test_sparring_view_accepts_nonstandard_result_choice(self) -> None:
        """Форма личной встречи передаёт явного победителя без чекбокса."""
        match = self._make_sparring_match()
        self.client.force_login(self.player1.user)
        with patch(
            "apps.tournaments.proposal_service.notify_participants_match_result_confirmed"
        ):
            response = self.client.post(
                reverse("propose_result", args=[match.pk]),
                {
                    "result": "nonstandard_win",
                    "p1s1": "6",
                    "p2s1": "1",
                    "p1s2": "3",
                    "p2s2": "5",
                },
            )

        self.assertEqual(response.status_code, 302)
        match.refresh_from_db()
        self.assertEqual(match.winner_id, self.player1.pk)
        self.assertTrue(match.is_nonstandard_score)

    def test_sparring_form_offers_nonstandard_winner_choices(self) -> None:
        """На странице спарринговых матчей есть явный выбор победителя при недоигранном счёте."""
        self._make_sparring_match()
        self.client.force_login(self.player1.user)

        response = self.client.get(reverse("my_sparring_matches"), follow=True)

        self.assertContains(response, 'value="nonstandard_win"')
        self.assertContains(response, 'value="nonstandard_loss"')

    def test_admin_form_accepts_nonstandard_sparring_score(self) -> None:
        """Админка спарринга разрешает недоигранный счёт с явным победителем."""
        match = self._make_sparring_match()
        data = model_to_dict(match)
        data.update(
            {
                "status": Match.MatchStatus.COMPLETED,
                "winner": self.player1.pk,
                "player1_set1": 6,
                "player2_set1": 1,
                "player1_set2": 3,
                "player2_set2": 5,
                "is_nonstandard_score": True,
            }
        )

        form = SparringMatchAdminForm(data, instance=match)

        self.assertTrue(form.is_valid(), form.errors)
