"""Обработка окон постоплаты турниров."""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone
from loguru import logger

from apps.core.telegram_notify import (
    notify_tournament_insufficient_participants,
    notify_tournament_postpayment_preopen_reminder,
)
from apps.tournaments.models import Tournament, TournamentStatus
from apps.tournaments.postpayment import (
    PostpaymentWindowError,
    finalize_postpayment_window,
    get_pending_postpayment_users,
    get_postpayment_progress,
    is_postpayment_decision_required,
    mark_postpayment_decision_required,
    open_postpayment_window,
    send_1h_reminders,
    settle_postpayment_with_available_fancoin,
    sync_postpayment_invoices_deadline,
)

PREOPEN_REMINDER_LEAD_HOURS = 2


class Command(BaseCommand):
    """Cron-команда обработки постоплаты турниров."""

    help = (
        "Списывает FT при появлении баланса, отправляет напоминания по постоплате "
        "(включая предварительное напоминание админу перед запуском окна), "
        "закрывает истёкшие окна и формирует сетки после оплаты."
    )

    def handle(self, *args, **options):
        """Выполнить обработку активных и планируемых окон постоплаты."""
        fancoin_settled = settle_postpayment_with_available_fancoin()
        reminders_sent = send_1h_reminders()
        now = timezone.now()

        preopen_notified = 0
        auto_opened = 0
        blocked_underfill = 0

        candidates = Tournament.objects.filter(
            allow_postpayment=True,
            is_retroactive=False,
            postpayment_window_started_at__isnull=True,
            bracket_generated=False,
        ).exclude(
            status__in=(TournamentStatus.CANCELLED, TournamentStatus.COMPLETED),
        )

        for tournament in candidates:
            planned_open_at = tournament.get_planned_postpayment_open_at()
            if planned_open_at is None:
                continue

            # Предварительное напоминание админу за 2 часа до планового запуска окна
            if (
                tournament.postpayment_preopen_notified_at is None
                and now
                < planned_open_at
                <= now + timedelta(hours=PREOPEN_REMINDER_LEAD_HOURS)
            ):
                pending_count = len(get_pending_postpayment_users(tournament))
                open_local = timezone.localtime(planned_open_at).strftime(
                    "%d.%m.%Y %H:%M"
                )
                notify_tournament_postpayment_preopen_reminder(
                    tournament,
                    open_at_str=open_local,
                    pending_count=pending_count,
                )
                tournament.postpayment_preopen_notified_at = now
                tournament.save(
                    update_fields=["postpayment_preopen_notified_at", "updated_at"]
                )
                preopen_notified += 1

            # Авто-открытие окна постоплаты за N часов до старта турнира (если старт известен)
            start_at = tournament.get_start_datetime()
            if start_at is None or start_at <= now:
                continue
            hours = tournament.get_postpayment_deadline_hours()
            open_at = start_at - timedelta(hours=hours)
            if now < open_at:
                continue

            # Защита от рассылки счетов при недоборе минимального количества участников
            if not tournament.has_minimum_participants():
                blocked_underfill += 1
                if tournament.insufficient_participants_notified_at is None:
                    notify_tournament_insufficient_participants(tournament)
                    if tournament.club_id:
                        try:
                            from apps.clubs.notifications import (
                                send_tournament_insufficient_to_club,
                            )

                            send_tournament_insufficient_to_club(tournament)
                        except Exception as exc:
                            logger.warning(
                                "Club insufficient notify failed for {}: {}",
                                tournament.slug,
                                exc,
                            )
                    tournament.insufficient_participants_notified_at = now
                    tournament.save(
                        update_fields=[
                            "insufficient_participants_notified_at",
                            "updated_at",
                        ]
                    )
                continue

            try:
                open_postpayment_window(tournament)
            except PostpaymentWindowError as exc:
                self.stderr.write(
                    f"Не открыто окно постоплаты турнира {tournament.pk}: {exc}"
                )
                continue
            auto_opened += 1
            self.stdout.write(
                self.style.SUCCESS(f"Авто-открыто окно постоплаты: {tournament.slug}")
            )

        processed = 0
        decisions_notified = 0
        tournaments = (
            Tournament.objects.filter(
                postpayment_window_started_at__isnull=False,
                bracket_generated=False,
                is_retroactive=False,
            )
            .exclude(
                status__in=(TournamentStatus.CANCELLED, TournamentStatus.COMPLETED),
            )
            .distinct()
        )
        for tournament in tournaments:
            # Подтянуть due_at из postpayment_deadline_hours (если админ продлил окно).
            sync_postpayment_invoices_deadline(tournament)
            progress = get_postpayment_progress(tournament)
            is_completed = bool(progress["completed"])
            pending_users = get_pending_postpayment_users(tournament)
            if is_completed or not pending_users:
                ok, _msg = finalize_postpayment_window(tournament)
                if ok:
                    processed += 1
                continue
            if is_postpayment_decision_required(tournament, now=now):
                if mark_postpayment_decision_required(tournament):
                    decisions_notified += 1

        self.stdout.write(
            self.style.SUCCESS(
                "Postpayment processed: "
                f"fancoin_settled={fancoin_settled}, "
                f"reminders={reminders_sent}, "
                f"preopen_notified={preopen_notified}, "
                f"finalized={processed}, "
                f"decisions_notified={decisions_notified}, "
                f"auto_opened={auto_opened}, "
                f"blocked_underfill={blocked_underfill}"
            )
        )
