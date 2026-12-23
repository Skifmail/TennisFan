"""Интеграционные и unit-тесты ретроактивного управления турнирами («полный пульт»)."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.notifications.models import Notification
from apps.subscriptions.models import (
    FancoinTransaction,
    SubscriptionTier,
    UserSubscription,
)
from apps.tournaments.cancel import cancel_tournament
from apps.tournaments.fan import check_and_generate_past_deadline_brackets
from apps.tournaments.manual_stages import (
    add_stage,
    add_stage_match,
    delete_manual_stage,
    delete_stage_match,
)
from apps.tournaments.models import (
    ManualTournamentStage,
    Match,
    PairingMode,
    SeasonPoints,
    TournamentEntryPayment,
    TournamentFormat,
    TournamentOnsitePayment,
    TournamentPlayerResult,
    TournamentPostpaymentInvoice,
    TournamentRegistrationCoverage,
    TournamentStatus,
    TournamentTeam,
    TournamentVariant,
)
from apps.tournaments.overdue import notify_overdue_matches_for_formats
from apps.tournaments.postpayment import (
    is_postpayment_decision_required,
    send_1h_reminders,
    settle_postpayment_with_available_fancoin,
)
from apps.tournaments.retroactive import (
    enable_retroactive_mode,
    find_former_participants,
    set_retroactive_payment_status,
)
from tests.support.factories import make_player, make_tournament, make_user


def _grant_subscription_with_ft(user, ft_balance: int = 500) -> UserSubscription:
    """Выдать пользователю активную подписку с балансом FT."""
    tier, _ = SubscriptionTier.objects.get_or_create(
        name="retro_test_tier",
        defaults={
            "display_name": "Retro Test Tier",
            "price": Decimal("990.00"),
            "sort_order": 10,
            "is_visible": True,
        },
    )
    sub, _ = UserSubscription.objects.update_or_create(
        user=user,
        defaults={
            "tier": tier,
            "end_date": timezone.now() + timedelta(days=30),
            "fancoin_balance": ft_balance,
        },
    )
    return sub


@override_settings(
    SECURE_SSL_REDIRECT=False,
    ALLOWED_HOSTS=["testserver"],
    COMPLETION_NOTIFY_SYNC=True,
)
class RetroactiveTournamentWorkflowTests(TestCase):
    """Полный сквозной сценарий ретроактивного управления турнирами."""

    def setUp(self) -> None:
        self.admin = make_user(
            email="retro-admin@test.local",
            is_staff=True,
            is_superuser=True,
            first_name="Админ",
            last_name="Ретро",
        )
        self.players = [
            make_player(
                email_suffix=f"retro-p{i}",
                points=1500 - i * 50,
                first_name=f"Игрок{i}",
                last_name=f"Фамилия{i}",
            )
            for i in range(6)
        ]
        self.client.force_login(self.admin)

    def test_cancelled_tvd_full_retroactive_lifecycle(self) -> None:
        """Отменённый ТВД: тихое восстановление, возврат удалённых, оплаты, этапы, итоги."""
        tournament = make_tournament(
            slug="retro-tvd-cup",
            name="Прошедший ТВД",
            format=TournamentFormat.WEEKEND_DAY,
            entry_fee=Decimal("2000.00"),
            allow_postpayment=True,
            allow_onsite_payment=True,
            start_date=date.today() - timedelta(days=7),
            end_date=date.today() - timedelta(days=6),
            registration_deadline=timezone.now() - timedelta(days=8),
            max_participants=16,
        )
        # Участники 0..2 зарегистрированы; у 0 есть подписка и покрытие FT, у 1 — оплата онлайн,
        # у 2 — постоплата, у 3 — был удалён ранее со следом оплаты/FT.
        sub0 = _grant_subscription_with_ft(self.players[0].user, ft_balance=300)
        TournamentRegistrationCoverage.objects.create(
            tournament=tournament,
            user=self.players[0].user,
            coverage_type=TournamentRegistrationCoverage.CoverageType.SUBSCRIPTION_SLOT,
        )
        TournamentEntryPayment.objects.create(
            tournament=tournament,
            user=self.players[1].user,
        )
        TournamentPostpaymentInvoice.objects.create(
            tournament=tournament,
            user=self.players[2].user,
            amount=Decimal("2000.00"),
            due_at=timezone.now() - timedelta(days=7),
            status=TournamentPostpaymentInvoice.Status.PENDING,
        )
        # Игрок 3 был удалён ранее, но оставил след операции FT.
        FancoinTransaction.objects.create(
            user=self.players[3].user,
            amount=100,
            direction=FancoinTransaction.Direction.CHARGE,
            reason=FancoinTransaction.Reason.TOURNAMENT_REGISTRATION,
            tournament=tournament,
            balance_after=0,
        )
        tournament.participants.set(self.players[:3])

        # Отменяем турнир (симуляция прошлой отмены — FT возвращаются игроку 0).
        cancel_tournament(tournament, notify_message="Турнир отменён")

        tournament.refresh_from_db()
        self.assertEqual(tournament.status, TournamentStatus.CANCELLED)
        sub0.refresh_from_db()
        balance_after_cancel = sub0.fancoin_balance
        ft_tx_count_after_cancel = FancoinTransaction.objects.filter(
            tournament=tournament
        ).count()
        Notification.objects.all().delete()

        # 1. На странице управления видна кнопка восстановления в ретро-режим.
        manage_url = reverse("tournament_manage", args=[tournament.slug])
        resp = self.client.get(manage_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Восстановить для ручного ввода")

        # 2. Включаем ретроактивный режим (одним кликом, без дат в будущем, без списания FT).
        with (
            patch("apps.telegram_bot.notifications.notify_tournament_start") as m_start,
            patch("apps.telegram_bot.notifications.notify_match_created") as m_created,
            patch(
                "apps.tournaments.proposal_service.notify_participants_match_result_confirmed"
            ) as m_result,
            patch(
                "apps.tournaments.completion_notify.notify_tournament_completed"
            ) as m_completed,
        ):
            enable_resp = self.client.post(
                reverse("tournament_manage_enable_retroactive", args=[tournament.slug])
            )
            self.assertRedirects(enable_resp, manage_url)
            tournament.refresh_from_db()
            self.assertTrue(tournament.is_retroactive)
            self.assertEqual(tournament.status, TournamentStatus.ACTIVE)
            self.assertEqual(tournament.pairing_mode, PairingMode.MANUAL)
            self.assertTrue(tournament.bracket_generated)
            self.assertIsNotNone(tournament.manual_started_at)

            # FT не тронуты и не списаны повторно!
            sub0.refresh_from_db()
            self.assertEqual(sub0.fancoin_balance, balance_after_cancel)
            self.assertEqual(
                FancoinTransaction.objects.filter(tournament=tournament).count(),
                ft_tx_count_after_cancel,
            )
            # Висящий инвойс постоплаты тихо закрыт.
            inv2 = TournamentPostpaymentInvoice.objects.get(
                tournament=tournament, user=self.players[2].user
            )
            self.assertEqual(inv2.status, TournamentPostpaymentInvoice.Status.CANCELLED)

            # 3. Удалённый игрок 3 виден в блоке «Ранее участвовавшие» и возвращается без оплаты/редиректа.
            former = find_former_participants(tournament)
            self.assertEqual([c.player.pk for c in former], [self.players[3].pk])
            add_resp = self.client.post(
                reverse("tournament_manage_add_participant", args=[tournament.slug]),
                {"player_id": self.players[3].pk},
            )
            self.assertRedirects(add_resp, manage_url)
            self.assertTrue(
                tournament.participants.filter(pk=self.players[3].pk).exists()
            )

            # 4. Вручную проставляем разные статусы оплаты всем 4 игрокам (без списания FT).
            pay_url = reverse(
                "tournament_manage_set_retroactive_payment", args=[tournament.slug]
            )
            for player, state in (
                (self.players[0], "onsite_received"),
                (self.players[1], "online_paid"),
                (self.players[2], "covered_admin"),
                (self.players[3], "unpaid"),
            ):
                r = self.client.post(
                    pay_url, {"user_id": player.user_id, "payment_state": state}
                )
                self.assertRedirects(r, manage_url)

            self.assertTrue(
                TournamentOnsitePayment.objects.filter(
                    tournament=tournament,
                    user=self.players[0].user,
                    status=TournamentOnsitePayment.Status.RECEIVED,
                ).exists()
            )
            self.assertTrue(
                TournamentEntryPayment.objects.filter(
                    tournament=tournament, user=self.players[1].user
                ).exists()
            )
            self.assertTrue(
                TournamentRegistrationCoverage.objects.filter(
                    tournament=tournament,
                    user=self.players[2].user,
                    coverage_type=TournamentRegistrationCoverage.CoverageType.ADMIN_GRANTED,
                ).exists()
            )
            # Повторная смена статуса оплаты соблюдает DB unique & check constraints.
            r = self.client.post(
                pay_url,
                {
                    "user_id": self.players[0].user_id,
                    "payment_state": "online_paid",
                },
            )
            self.assertRedirects(r, manage_url)
            r = self.client.post(
                pay_url,
                {
                    "user_id": self.players[0].user_id,
                    "payment_state": "onsite_received",
                },
            )
            self.assertRedirects(r, manage_url)

            # 5. Открываем конструктор этапов (работает даже для TVD!) и создаём этап свободных матчей.
            stages_url = reverse("tournament_manage_stages", args=[tournament.slug])
            self.assertEqual(self.client.get(stages_url).status_code, 200)

            r = self.client.post(
                stages_url,
                {
                    "action": "add_stage",
                    "tour_name": "Основной день",
                    "name": "Свободные игры",
                    "kind": ManualTournamentStage.Kind.CUSTOM_MATCHES,
                },
            )
            self.assertRedirects(r, stages_url)
            stage = tournament.manual_stages.get(name="Свободные игры")

            # Добавляем 2 произвольных матча + 1 лишний, который удаляем.
            for p1, p2, rname in (
                (self.players[0], self.players[1], "Полуфинал 1"),
                (self.players[2], self.players[3], "Полуфинал 2"),
                (self.players[0], self.players[3], "Лишний матч"),
            ):
                r = self.client.post(
                    stages_url,
                    {
                        "action": "add_stage_match",
                        "stage_id": stage.pk,
                        "player1_token": f"p:{p1.pk}",
                        "player2_token": f"p:{p2.pk}",
                        "round_name": rname,
                    },
                )
                self.assertRedirects(r, stages_url)

            extra_match = stage.matches.get(round_name="Лишний матч")
            r = self.client.post(
                stages_url,
                {"action": "delete_stage_match", "match_id": extra_match.pk},
            )
            self.assertRedirects(r, stages_url)
            self.assertEqual(stage.matches.count(), 2)

            # У всех матчей ретро-турнира нет дедлайнов.
            self.assertFalse(stage.matches.filter(deadline__isnull=False).exists())

            # 6. Вносим счета по матчам: пока турнир в черновике (не завершён),
            # матчи не меняют рейтинг/статистику и не светятся публично.
            p0_points_before = self.players[0].total_points
            for match in stage.matches.order_by("pk"):
                res = self.client.post(
                    reverse(
                        "tournament_manage_match_result",
                        args=[tournament.slug, match.pk],
                    ),
                    {
                        "winner_id": match.player1_id,
                        "score1": 6,
                        "score2": 3,
                        "set2_p1": 6,
                        "set2_p2": 4,
                        "next": stages_url,
                    },
                )
                self.assertRedirects(res, stages_url)

            self.players[0].refresh_from_db()
            self.assertEqual(self.players[0].total_points, p0_points_before)
            self.assertEqual(self.players[0].matches_played, 0)
            self.assertEqual(self.players[0].matches_won, 0)

            # Черновые матчи не видны на главной, в /results/, в профиле и по прямой ссылке для игрока.
            first_match = stage.matches.order_by("pk").first()
            assert first_match is not None
            from apps.core.views import _build_recent_matches

            self.assertFalse(
                any(item["id"] == first_match.pk for item in _build_recent_matches())
            )
            results_resp = self.client.get(reverse("results"))
            self.assertEqual(results_resp.status_code, 200)
            self.assertFalse(
                any(m.pk == first_match.pk for m in results_resp.context["matches"])
            )
            profile_resp = self.client.get(
                reverse("profile", args=[self.players[0].pk])
            )
            self.assertEqual(profile_resp.status_code, 200)
            self.assertEqual(
                len(profile_resp.context["recent_matches"]),
                0,
            )
            # Обычный игрок получает 404 на карточке чернового матча.
            player_client = self.client.__class__()
            player_client.force_login(self.players[0].user)
            self.assertEqual(
                player_client.get(
                    reverse("match_detail", args=[first_match.pk])
                ).status_code,
                404,
            )
            # Организатор может открыть карточку чернового матча.
            self.assertEqual(
                self.client.get(
                    reverse("match_detail", args=[first_match.pk])
                ).status_code,
                200,
            )

            # Создаём финальный этап олимпийки для 2 победителей и играем финал.
            r = self.client.post(
                stages_url,
                {
                    "action": "add_stage",
                    "tour_name": "Финал",
                    "name": "Финал",
                    "kind": ManualTournamentStage.Kind.KNOCKOUT,
                    "members": [f"p:{self.players[0].pk}", f"p:{self.players[2].pk}"],
                    f"position_p:{self.players[0].pk}": "1",
                    f"position_p:{self.players[2].pk}": "2",
                },
            )
            self.assertRedirects(r, stages_url)
            final_stage = tournament.manual_stages.get(name="Финал")
            final_match = final_stage.matches.get()
            res = self.client.post(
                reverse(
                    "tournament_manage_match_result",
                    args=[tournament.slug, final_match.pk],
                ),
                {
                    "winner_id": self.players[0].pk,
                    "score1": 6,
                    "score2": 2,
                    "set2_p1": 6,
                    "set2_p2": 4,
                    "next": stages_url,
                },
            )
            self.assertRedirects(res, stages_url)

            # Проверяем: ни одного промежуточного уведомления не было!
            m_start.assert_not_called()
            m_created.assert_not_called()
            m_result.assert_not_called()
            self.assertEqual(Notification.objects.count(), 0)

            # 7. Предпросмотр и публикация итогов -> сезонные очки, TournamentPlayerResult и ровно 1 финальное уведомление.
            preview_resp = self.client.post(
                stages_url,
                {
                    "action": "preview_places",
                    f"place_from_{final_stage.pk}": "1",
                    f"place_from_{stage.pk}": "3",
                },
            )
            self.assertEqual(preview_resp.status_code, 200)
            sig = preview_resp.context["placement_signature"]
            self.assertTrue(sig)

            with self.captureOnCommitCallbacks(execute=True):
                pub_resp = self.client.post(
                    stages_url,
                    {
                        "action": "publish_places",
                        "signature": sig,
                        f"place_from_{final_stage.pk}": "1",
                        f"place_from_{stage.pk}": "3",
                    },
                )
            self.assertRedirects(pub_resp, stages_url)
            tournament.refresh_from_db()
            self.assertEqual(tournament.status, TournamentStatus.COMPLETED)

            # После завершения турнира статистика и FAN-рейтинг начислены, матчи видны публично.
            self.players[0].refresh_from_db()
            self.assertGreater(self.players[0].total_points, p0_points_before)
            self.assertEqual(self.players[0].matches_played, 2)
            self.assertEqual(self.players[0].matches_won, 2)
            self.assertFalse(
                tournament.matches.filter(
                    rating_status=Match.RatingCalcStatus.PENDING
                ).exists()
            )
            self.assertTrue(
                any(item["id"] == first_match.pk for item in _build_recent_matches())
            )
            results_after = self.client.get(reverse("results"))
            self.assertTrue(
                any(m.pk == first_match.pk for m in results_after.context["matches"])
            )
            profile_after = self.client.get(
                reverse("profile", args=[self.players[0].pk])
            )
            self.assertEqual(len(profile_after.context["recent_matches"]), 2)
            self.assertEqual(
                player_client.get(
                    reverse("match_detail", args=[first_match.pk])
                ).status_code,
                200,
            )
            self.assertEqual(
                TournamentPlayerResult.objects.filter(tournament=tournament).count(), 4
            )
            winner_res = TournamentPlayerResult.objects.get(
                tournament=tournament, player=self.players[0]
            )
            self.assertEqual(winner_res.place, 1)
            self.assertGreater(winner_res.fan_points, 0)
            self.assertTrue(
                SeasonPoints.objects.filter(
                    player=self.players[0], current_season_points__gt=0
                ).exists()
            )
            # Только одно финальное уведомление об итогах!
            m_completed.assert_called_once_with(tournament.pk)

            # FT по-прежнему не списались за весь цикл!
            sub0.refresh_from_db()
            self.assertEqual(sub0.fancoin_balance, balance_after_cancel)

            # Публичная страница ТВД отображает этапы и итоги без ошибок.
            detail_resp = self.client.get(
                reverse("tournament_detail", args=[tournament.slug])
            )
            self.assertEqual(detail_resp.status_code, 200)
            self.assertContains(detail_resp, "Свободные игры")
            self.assertContains(detail_resp, "Финал")

    def test_retroactive_doubles_compose_pairs_and_remove_unmatched(self) -> None:
        """Парный ретро-турнир: можно добавлять игроков, собирать пары и удалять неигравших."""
        tournament = make_tournament(
            slug="retro-doubles-rr",
            name="Ретро парный",
            format=TournamentFormat.ROUND_ROBIN,
            variant=TournamentVariant.DOUBLES,
            entry_fee=Decimal("1500.00"),
            status=TournamentStatus.CANCELLED,
            start_date=date.today() - timedelta(days=5),
        )
        enable_retroactive_mode(tournament)

        manage_url = reverse("tournament_manage", args=[tournament.slug])
        for p in self.players[:5]:
            r = self.client.post(
                reverse("tournament_manage_add_participant", args=[tournament.slug]),
                {"player_id": p.pk},
            )
            self.assertRedirects(r, manage_url)

        # Собираем две пары из 4 одиночных заявок.
        for a, b in ((0, 1), (2, 3)):
            r = self.client.post(
                reverse("tournament_manage_compose_pair", args=[tournament.slug]),
                {"player1_id": self.players[a].pk, "player2_id": self.players[b].pk},
            )
            self.assertRedirects(r, manage_url)

        self.assertEqual(tournament.teams.filter(player2__isnull=False).count(), 2)
        solo_team = tournament.teams.get(player1=self.players[4], player2__isnull=True)

        # Одиночную команду без матчей можно удалить тихо без уведомлений.
        Notification.objects.all().delete()
        r = self.client.post(
            reverse("tournament_manage_remove_participant", args=[tournament.slug]),
            {"team_id": solo_team.pk},
        )
        self.assertRedirects(r, manage_url)
        self.assertFalse(TournamentTeam.objects.filter(pk=solo_team.pk).exists())
        self.assertEqual(Notification.objects.count(), 0)

        # Если команда уже в матче — удаление блокируется.
        full_teams = list(tournament.teams.filter(player2__isnull=False).order_by("pk"))
        add_stage(
            tournament,
            "Парный круг",
            ManualTournamentStage.Kind.CUSTOM_MATCHES,
            [],
        )
        stage = tournament.manual_stages.get()
        match = add_stage_match(
            tournament,
            stage.pk,
            f"t:{full_teams[0].pk}",
            f"t:{full_teams[1].pk}",
            round_name="Финал пар",
        )
        self.assertEqual(match.team1_id, full_teams[0].pk)

        r = self.client.post(
            reverse("tournament_manage_remove_participant", args=[tournament.slug]),
            {"team_id": full_teams[0].pk},
        )
        self.assertRedirects(r, manage_url)
        self.assertTrue(TournamentTeam.objects.filter(pk=full_teams[0].pk).exists())

        # После удаления несыгранного матча этап и команду снова можно удалить.
        delete_stage_match(tournament, match.pk)
        delete_manual_stage(tournament, stage.pk)
        self.assertFalse(tournament.manual_stages.exists())

    def test_retroactive_cron_and_automation_guards(self) -> None:
        """Все cron-команды, постоплата, просрочки и напоминания игнорируют ретро-турниры."""
        past = timezone.now() - timedelta(days=2)
        for fmt in (
            TournamentFormat.SINGLE_ELIMINATION,
            TournamentFormat.OLYMPIC_CONSOLATION,
            TournamentFormat.ROUND_ROBIN,
            TournamentFormat.WEEKEND_DAY,
        ):
            t = make_tournament(
                slug=f"retro-guard-{fmt}",
                format=fmt,
                entry_fee=Decimal("1000.00"),
                allow_postpayment=True,
                start_date=date.today(),
                registration_deadline=past,
                postpayment_window_started_at=past,
                is_retroactive=True,
                pairing_mode=PairingMode.MANUAL,
                manual_started_at=past,
                bracket_generated=True,
                status=TournamentStatus.ACTIVE,
            )
            t.participants.set(self.players[:2])
            TournamentPostpaymentInvoice.objects.create(
                tournament=t,
                user=self.players[0].user,
                amount=Decimal("1000.00"),
                due_at=timezone.now() + timedelta(minutes=30),
                status=TournamentPostpaymentInvoice.Status.PENDING,
            )
            Match.objects.create(
                tournament=t,
                player1=self.players[0],
                player2=self.players[1],
                round_name="Круг 1",
                status=Match.MatchStatus.SCHEDULED,
                deadline=past,
            )
            self.assertFalse(is_postpayment_decision_required(t))

        self.assertEqual(check_and_generate_past_deadline_brackets(), 0)
        self.assertEqual(settle_postpayment_with_available_fancoin(), 0)
        self.assertEqual(send_1h_reminders(), 0)
        self.assertEqual(
            notify_overdue_matches_for_formats(
                (
                    TournamentFormat.SINGLE_ELIMINATION,
                    TournamentFormat.OLYMPIC_CONSOLATION,
                    TournamentFormat.ROUND_ROBIN,
                    TournamentFormat.WEEKEND_DAY,
                )
            ),
            (0, 0),
        )

        with (
            patch("apps.telegram_bot.notifications.notify_tournament_start") as m_start,
            patch(
                "apps.tournaments.proposal_service.notify_participants_match_result_confirmed"
            ) as m_res,
        ):
            call_command("send_tournament_start_reminders")
            call_command("olympic_process_overdue_matches")
            call_command("round_robin_process_overdue_matches")
            call_command("process_tournament_postpayment_window")
            m_start.assert_not_called()
            m_res.assert_not_called()

        # Ни один матч ретро-турниров не был переведён в walkover cron-ом.
        self.assertFalse(
            Match.objects.filter(
                tournament__is_retroactive=True,
                status=Match.MatchStatus.WALKOVER,
            ).exists()
        )

    def test_retroactive_payment_state_transitions_preserve_constraints(self) -> None:
        """Многократные переключения статусов оплаты не нарушают ограничения БД."""
        tournament = make_tournament(
            slug="retro-payments-constraints",
            format=TournamentFormat.OLYMPIC_CONSOLATION,
            entry_fee=Decimal("1200.00"),
            status=TournamentStatus.CANCELLED,
        )
        tournament.participants.add(self.players[0])
        enable_retroactive_mode(tournament)

        user = self.players[0].user
        for state in (
            "onsite_received",
            "covered_admin",
            "onsite_received",
            "online_paid",
            "unpaid",
            "onsite_received",
        ):
            set_retroactive_payment_status(tournament, user, state, actor=self.admin)
        active = TournamentOnsitePayment.objects.filter(
            tournament=tournament,
            user=user,
            status__in=(
                TournamentOnsitePayment.Status.EXPECTED,
                TournamentOnsitePayment.Status.RECEIVED,
            ),
        )
        self.assertEqual(active.count(), 1)
        self.assertEqual(active.get().status, TournamentOnsitePayment.Status.RECEIVED)
        self.assertIsNotNone(active.get().received_at)

    def test_retroactive_all_formats_supported_and_score_correction(self) -> None:
        """Ретро-режим работает для всех форматов и позволяет править счёт даже после следующего этапа."""
        for fmt in (
            TournamentFormat.SINGLE_ELIMINATION,
            TournamentFormat.OLYMPIC_CONSOLATION,
            TournamentFormat.ROUND_ROBIN,
            TournamentFormat.WEEKEND_DAY,
        ):
            with self.subTest(format=fmt):
                t = make_tournament(
                    slug=f"retro-fmt-{fmt}",
                    format=fmt,
                    status=TournamentStatus.UPCOMING,
                    start_date=date.today() - timedelta(days=3),
                    registration_deadline=timezone.now() - timedelta(days=4),
                )
                t.participants.set(self.players[:4])
                manage_url = reverse("tournament_manage", args=[t.slug])
                stages_url = reverse("tournament_manage_stages", args=[t.slug])

                r = self.client.post(
                    reverse("tournament_manage_enable_retroactive", args=[t.slug])
                )
                self.assertRedirects(r, manage_url)

                # Страница управления показывает чип «Ретроактивный» и не показывает авто-кнопку групп ТВД.
                manage_resp = self.client.get(manage_url)
                self.assertEqual(manage_resp.status_code, 200)
                self.assertContains(manage_resp, "data-retroactive-chip")
                self.assertNotContains(manage_resp, "Сформировать группы")

                # Создаём 2 этапа: сначала свободный матч, затем следующий этап.
                add_stage(t, "Этап 1", ManualTournamentStage.Kind.CUSTOM_MATCHES, [])
                st1 = t.manual_stages.get(name="Этап 1")
                m1 = add_stage_match(
                    t,
                    st1.pk,
                    f"p:{self.players[0].pk}",
                    f"p:{self.players[1].pk}",
                    round_name="Игра 1",
                )
                self.client.post(
                    reverse("tournament_manage_match_result", args=[t.slug, m1.pk]),
                    {
                        "winner_id": self.players[0].pk,
                        "score1": 6,
                        "score2": 4,
                        "set2_p1": 6,
                        "set2_p2": 4,
                        "next": stages_url,
                    },
                )
                add_stage(t, "Этап 2", ManualTournamentStage.Kind.CUSTOM_MATCHES, [])
                # В ретро-режиме счёт в этапе 1 (без next_match) по-прежнему можно исправить.
                fix_resp = self.client.post(
                    reverse("tournament_manage_match_result", args=[t.slug, m1.pk]),
                    {
                        "winner_id": self.players[0].pk,
                        "score1": 6,
                        "score2": 1,
                        "set2_p1": 6,
                        "set2_p2": 2,
                        "next": stages_url,
                    },
                )
                self.assertRedirects(fix_resp, stages_url)
                m1.refresh_from_db()
                self.assertEqual(m1.player2_set1, 1)
                self.assertEqual(m1.player2_set2, 2)

    @patch("apps.tournaments.cancel.send_tournament_cancelled_email")
    @patch("apps.tournaments.cancel.send_to_user_by_user")
    @patch("apps.tournaments.cancel.create_notification")
    def test_cancel_and_re_restore_retroactive_tournament_is_silent(
        self,
        mock_inapp: MagicMock,
        mock_tg: MagicMock,
        mock_email: MagicMock,
    ) -> None:
        """Отмена ретро-турнира проходит тихо, а затем его снова можно восстановить."""
        t = make_tournament(
            slug="retro-cancel-reopen",
            format=TournamentFormat.WEEKEND_DAY,
            status=TournamentStatus.CANCELLED,
            start_date=date.today() - timedelta(days=5),
            registration_deadline=timezone.now() - timedelta(days=6),
        )
        t.participants.set(self.players[:4])
        manage_url = reverse("tournament_manage", args=[t.slug])
        enable_url = reverse("tournament_manage_enable_retroactive", args=[t.slug])
        cancel_url = reverse("tournament_manage_cancel", args=[t.slug])

        # 1. Включаем режим ручного ввода.
        self.client.post(enable_url)
        t.refresh_from_db()
        self.assertTrue(t.is_retroactive)
        self.assertEqual(t.status, TournamentStatus.ACTIVE)

        # 2. Отменяем турнир: никаких писем/уведомлений быть не должно.
        resp_cancel = self.client.post(cancel_url)
        self.assertRedirects(resp_cancel, manage_url)
        t.refresh_from_db()
        self.assertEqual(t.status, TournamentStatus.CANCELLED)
        self.assertEqual(mock_email.call_count, 0)
        self.assertEqual(mock_tg.call_count, 0)
        self.assertEqual(mock_inapp.call_count, 0)

        # 3. На странице управления снова есть кнопка восстановления.
        resp_page = self.client.get(manage_url)
        self.assertEqual(resp_page.status_code, 200)
        self.assertContains(resp_page, "data-retroactive-restore-card")
        self.assertContains(resp_page, "Восстановить для ручного ввода")

        # 4. Повторно восстанавливаем турнир — он снова ACTIVE и готов к работе.
        resp_restore = self.client.post(enable_url)
        self.assertRedirects(resp_restore, manage_url)
        t.refresh_from_db()
        self.assertTrue(t.is_retroactive)
        self.assertEqual(t.status, TournamentStatus.ACTIVE)
        resp_after = self.client.get(manage_url)
        self.assertContains(resp_after, "data-retroactive-banner")
        self.assertContains(resp_after, "Открыть этапы, матчи и завершение")

    def test_nonstandard_score_allowed_only_with_checkbox(self) -> None:
        """Нестандартный счёт (например, 5:6) принимается при отметке галочки."""
        t = make_tournament(
            slug="retro-nonstandard-score",
            format=TournamentFormat.WEEKEND_DAY,
            status=TournamentStatus.UPCOMING,
            start_date=date.today() - timedelta(days=3),
            registration_deadline=timezone.now() - timedelta(days=4),
        )
        t.participants.set(self.players[:2])
        self.client.post(reverse("tournament_manage_enable_retroactive", args=[t.slug]))
        stages_url = reverse("tournament_manage_stages", args=[t.slug])
        add_stage(t, "Этап 1", ManualTournamentStage.Kind.CUSTOM_MATCHES, [])
        st = t.manual_stages.get(name="Этап 1")
        match = add_stage_match(
            t,
            st.pk,
            f"p:{self.players[0].pk}",
            f"p:{self.players[1].pk}",
            round_name="Матч 1",
        )
        result_url = reverse("tournament_manage_match_result", args=[t.slug, match.pk])

        # Без галочки 5:6 отклоняется.
        resp_reject = self.client.post(
            result_url,
            {
                "winner_id": self.players[1].pk,
                "score1": 5,
                "score2": 6,
                "next": stages_url,
            },
        )
        self.assertRedirects(resp_reject, stages_url)
        match.refresh_from_db()
        self.assertNotEqual(match.status, Match.MatchStatus.COMPLETED)

        # С галочкой allow_nonstandard=1 счёт 5:6 успешно сохраняется.
        resp_ok = self.client.post(
            result_url,
            {
                "winner_id": self.players[1].pk,
                "score1": 5,
                "score2": 6,
                "allow_nonstandard": "1",
                "next": stages_url,
            },
        )
        self.assertRedirects(resp_ok, stages_url)
        match.refresh_from_db()
        self.assertEqual(match.status, Match.MatchStatus.COMPLETED)
        self.assertEqual(match.winner_id, self.players[1].pk)
        self.assertEqual((match.player1_set1, match.player2_set1), (5, 6))

    def test_rename_stage_updates_name_tour_and_match_labels(self) -> None:
        """Организатор может переименовать этап и его тур даже после ввода счетов."""
        t = make_tournament(
            slug="retro-rename-stage",
            format=TournamentFormat.WEEKEND_DAY,
            status=TournamentStatus.UPCOMING,
            start_date=date.today() - timedelta(days=3),
            registration_deadline=timezone.now() - timedelta(days=4),
        )
        t.participants.set(self.players[:4])
        self.client.post(reverse("tournament_manage_enable_retroactive", args=[t.slug]))
        stages_url = reverse("tournament_manage_stages", args=[t.slug])
        add_stage(
            t,
            "Девушки",
            ManualTournamentStage.Kind.ROUND,
            [f"p:{self.players[0].pk}", f"p:{self.players[1].pk}"],
            tour_name="Основной этап",
        )
        add_stage(
            t,
            "Мужчины",
            ManualTournamentStage.Kind.CUSTOM_MATCHES,
            [],
            tour_name="Основной этап",
        )
        stage = t.manual_stages.get(name="Девушки")
        match = stage.matches.first()
        assert match is not None
        # Вносим результат матча, чтобы проверить переименование этапа с уже сыгранным матчем.
        self.client.post(
            reverse("tournament_manage_match_result", args=[t.slug, match.pk]),
            {
                "winner_id": match.player1_id,
                "score1": 6,
                "score2": 2,
                "next": stages_url,
            },
        )

        # Попытка переименовать в уже занятое имя в том же туре отклоняется.
        resp_dup = self.client.post(
            stages_url,
            {
                "action": "rename_stage",
                "stage_id": stage.pk,
                "name": "Мужчины",
                "tour_name": "Основной этап",
            },
        )
        self.assertEqual(resp_dup.status_code, 400)
        stage.refresh_from_db()
        self.assertEqual(stage.name, "Девушки")

        # Успешное переименование этапа и раздела/тура обновляет и round_name матча.
        resp_ok = self.client.post(
            stages_url,
            {
                "action": "rename_stage",
                "stage_id": stage.pk,
                "name": "Женский разряд",
                "tour_name": "Групповой этап",
            },
        )
        self.assertRedirects(resp_ok, stages_url)
        stage.refresh_from_db()
        match.refresh_from_db()
        self.assertEqual(stage.name, "Женский разряд")
        self.assertEqual(stage.tour_name, "Групповой этап")
        self.assertTrue(match.round_name.startswith("Женский разряд · "))

    def test_parallel_divisions_both_start_from_place_one(self) -> None:
        """Два непересекающихся этапа (например, Мужчины и Девушки) могут оба начинаться с 1-го места."""
        t = make_tournament(
            slug="retro-parallel-divisions",
            format=TournamentFormat.WEEKEND_DAY,
            status=TournamentStatus.UPCOMING,
            start_date=date.today() - timedelta(days=3),
            registration_deadline=timezone.now() - timedelta(days=4),
        )
        t.participants.set(self.players[:6])
        self.client.post(reverse("tournament_manage_enable_retroactive", args=[t.slug]))
        stages_url = reverse("tournament_manage_stages", args=[t.slug])
        add_stage(
            t,
            "Мужчины",
            ManualTournamentStage.Kind.ROUND,
            [f"p:{p.pk}" for p in self.players[:3]],
            tour_name="Основной этап",
        )
        add_stage(
            t,
            "Девушки",
            ManualTournamentStage.Kind.ROUND,
            [f"p:{p.pk}" for p in self.players[3:6]],
            tour_name="Основной этап",
        )
        men = t.manual_stages.get(name="Мужчины")
        women = t.manual_stages.get(name="Девушки")
        for match in t.matches.all():
            self.client.post(
                reverse("tournament_manage_match_result", args=[t.slug, match.pk]),
                {
                    "winner_id": match.player1_id,
                    "score1": 6,
                    "score2": 3,
                    "next": stages_url,
                },
            )
        sources = {
            f"place_from_{men.pk}": "1",
            f"place_from_{women.pk}": "1",
        }
        preview = self.client.post(stages_url, {"action": "preview_places", **sources})
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, "Предпросмотр общего зачёта")
        resp = self.client.post(
            stages_url,
            {
                "action": "publish_places",
                "signature": preview.context["placement_signature"],
                **sources,
            },
        )
        self.assertRedirects(resp, stages_url)
        t.refresh_from_db()
        self.assertEqual(t.status, TournamentStatus.COMPLETED)
        winners = list(
            TournamentPlayerResult.objects.filter(tournament=t, place=1).values_list(
                "player_id", flat=True
            )
        )
        self.assertEqual(len(winners), 2)
        self.assertEqual(TournamentPlayerResult.objects.filter(tournament=t).count(), 6)
