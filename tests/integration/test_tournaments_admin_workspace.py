"""Тесты редизайна раздела «Турниры» в Django Admin, жизненного цикла постоплаты и Зала славы."""

from __future__ import annotations

from datetime import time, timedelta
from unittest.mock import patch

import pytest
from django.contrib import admin
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.core.sports import Sport
from apps.tournaments.admin import SeasonArchiveAdmin
from apps.tournaments.fan import check_and_generate_past_deadline_brackets
from apps.tournaments.models import (
    SeasonArchive,
    SeasonPoints,
    TournamentDuration,
    TournamentFormat,
    TournamentPostpaymentInvoice,
    TournamentStatus,
)
from apps.tournaments.postpayment import (
    PostpaymentWindowError,
    cancel_postpayment_window,
    open_postpayment_window,
)
from apps.tournaments.templatetags.tournaments_admin_tags import (
    order_tournaments_models,
)
from tests.support.factories import make_club, make_player, make_tournament, make_user

pytestmark = pytest.mark.django_db


def test_order_tournaments_models_hides_internal_models_and_orders_cleanly() -> None:
    """Боковое меню скрывает дублирующие и служебные таблицы и добавляет «Центр турниров»."""
    app_dict = {
        "app_label": "tournaments",
        "app_url": "/admin/tournaments/",
        "models": [
            {
                "object_name": "SeasonArchive",
                "name": "Архивы сезонов",
                "admin_url": "/admin/tournaments/seasonarchive/",
            },
            {
                "object_name": "TVDGroup",
                "name": "Группы турниров «Группы + плей-офф»",
                "admin_url": "/admin/tournaments/tvdgroup/",
            },
            {
                "object_name": "TVDTournament",
                "name": "Турниры «Группы + плей-офф»",
                "admin_url": "/admin/tournaments/tvdtournament/",
            },
            {
                "object_name": "TVDGroupMember",
                "name": "Участники групп",
                "admin_url": "/admin/tournaments/tvdgroupmember/",
            },
            {
                "object_name": "SeasonRating",
                "name": "Рейтинги сезонов",
                "admin_url": "/admin/tournaments/seasonrating/",
            },
            {
                "object_name": "HeadToHead",
                "name": "Личные встречи",
                "admin_url": "/admin/tournaments/headtohead/",
            },
            {
                "object_name": "TournamentRegistrationCoverage",
                "name": "Покрытия регистраций",
                "admin_url": "/admin/tournaments/tournamentregistrationcoverage/",
            },
            {
                "object_name": "Tournament",
                "name": "Турниры",
                "admin_url": "/admin/tournaments/tournament/",
            },
            {
                "object_name": "Match",
                "name": "Матчи",
                "admin_url": "/admin/tournaments/match/",
            },
            {
                "object_name": "SeasonPoints",
                "name": "Сезонные очки",
                "admin_url": "/admin/tournaments/seasonpoints/",
            },
        ],
    }

    ordered = order_tournaments_models(app_dict)
    names = [item["object_name"] for item in ordered]
    labels = [item["name"] for item in ordered]

    assert names == [
        "TournamentsHub",
        "Tournament",
        "Match",
        "SeasonPoints",
        "SeasonArchive",
    ]
    assert labels == [
        "Центр турниров",
        "Все турниры",
        "Матчи и результаты",
        "Очки текущего сезона",
        "Зал славы (итоги сезонов)",
    ]

    # Не-tournaments приложение и уже преобразованный список возвращаются без ошибок
    other = order_tournaments_models(
        {
            "app_label": "users",
            "models": [{"object_name": "User", "name": "Пользователи"}],
        }
    )
    assert other == [{"object_name": "User", "name": "Пользователи"}]
    assert order_tournaments_models(other) == other


def test_open_postpayment_window_blocks_underfill_unless_forced() -> None:
    """Окно постоплаты не рассылает счета игрокам при недоборе минимума без force=True."""
    now = timezone.now()
    tournament = make_tournament(
        slug="postpayment-underfill-guard",
        entry_fee=1500,
        allow_postpayment=True,
        min_participants=4,
        max_participants=8,
        start_date=(now + timedelta(days=2)).date(),
        registration_deadline=now - timedelta(minutes=10),
    )
    p1 = make_player(email_suffix="pp-uf-1")
    p2 = make_player(email_suffix="pp-uf-2")
    tournament.participants.add(p1, p2)

    with (
        patch(
            "apps.tournaments.postpayment._send_postpayment_opened_notification"
        ) as mock_send,
        pytest.raises(PostpaymentWindowError, match="набрано 2 из минимум 4"),
    ):
        open_postpayment_window(tournament)

    mock_send.assert_not_called()
    tournament.refresh_from_db()
    assert tournament.postpayment_window_started_at is None
    assert tournament.postpayment_invoices.count() == 0

    # Принудительное открытие при явном подтверждении администратора работает
    with (
        patch(
            "apps.tournaments.postpayment._send_postpayment_opened_notification"
        ) as mock_send_force,
        patch(
            "apps.tournaments.postpayment.notify_tournament_postpayment_window_opened"
        ),
    ):
        created_count, _ = open_postpayment_window(tournament, force=True)

    assert created_count == 2
    assert mock_send_force.call_count == 2
    tournament.refresh_from_db()
    assert tournament.postpayment_window_started_at is not None


def test_cancel_postpayment_window_stops_pending_keeps_paid_and_can_reopen() -> None:
    """Остановка окна отменяет PENDING-счета, сохраняет PAID и позволяет открыть окно заново."""
    now = timezone.now()
    tournament = make_tournament(
        slug="postpayment-cancel-reopen",
        entry_fee=1200,
        allow_postpayment=True,
        min_participants=2,
        max_participants=8,
        start_date=(now + timedelta(days=3)).date(),
    )
    p1 = make_player(email_suffix="pp-cr-1")
    p2 = make_player(email_suffix="pp-cr-2")
    tournament.participants.add(p1, p2)

    with (
        patch("apps.tournaments.postpayment._send_postpayment_opened_notification"),
        patch(
            "apps.tournaments.postpayment.notify_tournament_postpayment_window_opened"
        ),
    ):
        created_count, _ = open_postpayment_window(tournament)
    assert created_count == 2

    inv1 = TournamentPostpaymentInvoice.objects.get(tournament=tournament, user=p1.user)
    inv2 = TournamentPostpaymentInvoice.objects.get(tournament=tournament, user=p2.user)
    inv1.status = TournamentPostpaymentInvoice.Status.PAID
    inv1.paid_at = now
    inv1.save(update_fields=["status", "paid_at"])

    with (
        patch("apps.tournaments.postpayment.send_to_user_by_user") as mock_tg,
        patch(
            "apps.tournaments.postpayment.notify_tournament_postpayment_window_cancelled"
        ) as mock_admin_notify,
    ):
        cancelled = cancel_postpayment_window(
            tournament, notify_participants=True, reason="перенос срока"
        )

    assert cancelled == 1
    mock_tg.assert_called_once()
    mock_admin_notify.assert_called_once()
    tournament.refresh_from_db()
    inv1.refresh_from_db()
    inv2.refresh_from_db()
    assert tournament.postpayment_window_started_at is None
    assert tournament.status == TournamentStatus.UPCOMING
    assert inv1.status == TournamentPostpaymentInvoice.Status.PAID
    assert inv2.status == TournamentPostpaymentInvoice.Status.CANCELLED

    # Повторный запуск окна переоткрывает только неоплаченный счёт inv2
    with (
        patch(
            "apps.tournaments.postpayment._send_postpayment_opened_notification"
        ) as mock_reopen_send,
        patch(
            "apps.tournaments.postpayment.notify_tournament_postpayment_window_opened"
        ),
    ):
        reopened_count, _ = open_postpayment_window(tournament)

    assert reopened_count == 1
    mock_reopen_send.assert_called_once()
    inv2.refresh_from_db()
    assert inv2.status == TournamentPostpaymentInvoice.Status.PENDING


def test_past_deadline_check_notifies_underfill_instead_of_opening_postpayment() -> (
    None
):
    """После дедлайна при недоборе минимума постоплата НЕ запускается, а админу уходит сигнал."""
    cache.delete("tournament_generate_brackets_last_run")
    now = timezone.now()
    tournament = make_tournament(
        slug="deadline-underfill-no-postpayment",
        format=TournamentFormat.SINGLE_ELIMINATION,
        entry_fee=1000,
        allow_postpayment=True,
        min_participants=4,
        max_participants=8,
        start_date=(now + timedelta(days=2)).date(),
        registration_deadline=now - timedelta(minutes=5),
    )
    p1 = make_player(email_suffix="dl-uf-1")
    p2 = make_player(email_suffix="dl-uf-2")
    tournament.participants.add(p1, p2)

    with (
        patch(
            "apps.core.telegram_notify.notify_tournament_insufficient_participants"
        ) as mock_insufficient,
        patch(
            "apps.tournaments.postpayment._send_postpayment_opened_notification"
        ) as mock_pp_send,
    ):
        generated = check_and_generate_past_deadline_brackets()

    assert generated == 0
    mock_insufficient.assert_called_once()
    mock_pp_send.assert_not_called()
    tournament.refresh_from_db()
    assert tournament.postpayment_window_started_at is None
    assert tournament.insufficient_participants_notified_at is not None
    assert tournament.postpayment_invoices.count() == 0


def test_process_postpayment_command_sends_preopen_reminder_and_guards_underfill() -> (
    None
):
    """Cron-команда отправляет напоминание админу за 2 часа до окна и не открывает окно при недоборе."""
    now = timezone.now()
    # Турнир 1: плановое открытие через ~1 час -> должно уйти предварительное напоминание админу
    soon_tournament = make_tournament(
        slug="cron-preopen-reminder",
        duration=TournamentDuration.MULTI_DAY,
        entry_fee=1500,
        allow_postpayment=True,
        min_participants=4,
        max_participants=8,
        start_date=(now + timedelta(days=2)).date(),
        registration_deadline=now + timedelta(hours=1),
    )
    soon_tournament.participants.add(make_player(email_suffix="cron-soon-1"))

    # Турнир 2: однодневный турнир, время открытия окна уже наступило (start_at через 2ч, окно 12ч), но недобор (1 из 4)
    start_dt = timezone.localtime(now + timedelta(hours=2))
    underfilled_due = make_tournament(
        slug="cron-underfill-blocked",
        duration=TournamentDuration.SINGLE_DAY,
        entry_fee=1500,
        allow_postpayment=True,
        postpayment_deadline_hours=12,
        min_participants=4,
        max_participants=8,
        start_date=start_dt.date(),
        start_time=time(start_dt.hour, start_dt.minute),
        registration_deadline=now - timedelta(minutes=15),
    )
    underfilled_due.participants.add(make_player(email_suffix="cron-uf-1"))

    with (
        patch(
            "apps.tournaments.management.commands.process_tournament_postpayment_window.notify_tournament_postpayment_preopen_reminder"
        ) as mock_preopen,
        patch(
            "apps.tournaments.management.commands.process_tournament_postpayment_window.notify_tournament_insufficient_participants"
        ) as mock_insufficient,
        patch(
            "apps.tournaments.postpayment._send_postpayment_opened_notification"
        ) as mock_player_pp,
    ):
        call_command("process_tournament_postpayment_window")
        # Повторный запуск не дублирует напоминание
        call_command("process_tournament_postpayment_window")

    mock_preopen.assert_called_once()
    mock_insufficient.assert_called_once()
    mock_player_pp.assert_not_called()

    soon_tournament.refresh_from_db()
    underfilled_due.refresh_from_db()
    assert soon_tournament.postpayment_preopen_notified_at is not None
    assert underfilled_due.postpayment_window_started_at is None
    assert underfilled_due.insufficient_participants_notified_at is not None

    # При сдвиге дедлайна регистрации метка предварительного напоминания сбрасывается
    soon_tournament.registration_deadline = now + timedelta(hours=5)
    soon_tournament.save()
    soon_tournament.refresh_from_db()
    assert soon_tournament.postpayment_preopen_notified_at is None


def test_admin_lifecycle_endpoints_and_workspace_hub(client: Client) -> None:
    """Админка позволяет управлять постоплатой, продлением, отменой и возобновлением прямо из карточки."""
    staff = make_user(
        email="tournaments-hub-admin@test.local",
        is_staff=True,
        is_superuser=True,
    )
    client.force_login(staff)

    now = timezone.now()
    tournament = make_tournament(
        slug="admin-lifecycle-cup",
        name="Кубок Управления",
        entry_fee=1400,
        allow_postpayment=True,
        min_participants=2,
        max_participants=8,
        start_date=(now + timedelta(days=3)).date(),
        registration_deadline=now + timedelta(days=1),
    )
    p1 = make_player(email_suffix="adm-lc-1")
    p2 = make_player(email_suffix="adm-lc-2")
    tournament.participants.add(p1, p2)

    # 1. Центр турниров (/admin/tournaments/) и список турниров открываются корректно
    hub_resp = client.get("/admin/tournaments/", secure=True)
    assert hub_resp.status_code == 200
    hub_html = hub_resp.content.decode()
    assert "Центр управления турнирами" in hub_html
    assert "Создать турнир" in hub_html

    list_resp = client.get(
        reverse("admin:tournaments_tournament_changelist"), secure=True
    )
    assert list_resp.status_code == 200
    assert "Кубок Управления" in list_resp.content.decode()

    # 2. Карточка турнира содержит операционную панель жизненного цикла
    change_url = reverse("admin:tournaments_tournament_change", args=[tournament.pk])
    change_resp = client.get(change_url, secure=True)
    assert change_resp.status_code == 200
    assert "Операционное управление турниром" in change_resp.content.decode()

    # 3. Запуск и остановка окна постоплаты через lifecycle POST endpoints
    open_url = reverse(
        "admin:tournaments_tournament_lifecycle_open_postpayment", args=[tournament.pk]
    )
    cancel_pp_url = reverse(
        "admin:tournaments_tournament_lifecycle_cancel_postpayment",
        args=[tournament.pk],
    )
    with (
        patch("apps.tournaments.postpayment._send_postpayment_opened_notification"),
        patch(
            "apps.tournaments.postpayment.notify_tournament_postpayment_window_opened"
        ),
    ):
        resp = client.post(open_url, secure=True)
    assert resp.status_code == 302
    tournament.refresh_from_db()
    assert tournament.postpayment_window_started_at is not None
    assert (
        tournament.postpayment_invoices.filter(
            status=TournamentPostpaymentInvoice.Status.PENDING
        ).count()
        == 2
    )

    with (
        patch("apps.tournaments.postpayment.send_to_user_by_user"),
        patch(
            "apps.tournaments.postpayment.notify_tournament_postpayment_window_cancelled"
        ),
    ):
        resp = client.post(cancel_pp_url, secure=True)
    assert resp.status_code == 302
    tournament.refresh_from_db()
    assert tournament.postpayment_window_started_at is None
    assert (
        tournament.postpayment_invoices.filter(
            status=TournamentPostpaymentInvoice.Status.PENDING
        ).count()
        == 0
    )

    # 4. Продление регистрации
    new_deadline = timezone.localtime(now + timedelta(days=4)).replace(
        second=0, microsecond=0
    )
    new_start = (new_deadline + timedelta(days=1)).date()
    extend_url = reverse(
        "admin:tournaments_tournament_lifecycle_extend_registration",
        args=[tournament.pk],
    )
    resp = client.post(
        extend_url,
        data={
            "registration_deadline": new_deadline.strftime("%Y-%m-%dT%H:%M"),
            "start_date": new_start.isoformat(),
        },
        secure=True,
    )
    assert resp.status_code == 302
    tournament.refresh_from_db()
    assert tournament.start_date == new_start

    # 5. Отмена и последующее возобновление турнира
    cancel_t_url = reverse(
        "admin:tournaments_tournament_lifecycle_cancel_tournament", args=[tournament.pk]
    )
    with patch("apps.tournaments.cancel.send_to_user_by_user"):
        resp = client.post(cancel_t_url, secure=True)
    assert resp.status_code == 302
    tournament.refresh_from_db()
    assert tournament.status == TournamentStatus.CANCELLED
    assert tournament.postpayment_window_started_at is None

    reopen_url = reverse(
        "admin:tournaments_tournament_lifecycle_reopen_tournament", args=[tournament.pk]
    )
    reopen_deadline = timezone.localtime(now + timedelta(days=5)).replace(
        second=0, microsecond=0
    )
    reopen_start = (reopen_deadline + timedelta(days=1)).date()
    resp = client.post(
        reopen_url,
        data={
            "registration_deadline": reopen_deadline.strftime("%Y-%m-%dT%H:%M"),
            "start_date": reopen_start.isoformat(),
        },
        secure=True,
    )
    assert resp.status_code == 302
    tournament.refresh_from_db()
    assert tournament.status == TournamentStatus.UPCOMING
    assert tournament.start_date == reopen_start


def test_season_archive_hall_of_fame_and_club_tournament_admin_compatibility(
    client: Client,
) -> None:
    """Зал славы показывает карточки сезонов и ведёт в профиль игрока, а ClubTournamentAdmin совместим."""
    staff = make_user(
        email="hall-of-fame-admin@test.local",
        is_staff=True,
        is_superuser=True,
    )
    client.force_login(staff)

    p1 = make_player(email_suffix="hof-1")
    p1.city = "Москва"
    p1.save(update_fields=["city"])
    p2 = make_player(email_suffix="hof-2")
    p2.city = "Казань"
    p2.save(update_fields=["city"])
    SeasonArchive.objects.create(
        player=p1,
        sport=Sport.TENNIS,
        season_name="Зима",
        season_year=2026,
        final_points=450,
        final_rank=1,
    )
    SeasonArchive.objects.create(
        player=p2,
        sport=Sport.TENNIS,
        season_name="Зима",
        season_year=2026,
        final_points=320,
        final_rank=2,
    )
    SeasonPoints.objects.update_or_create(
        player=p1,
        defaults={
            "current_season_points": 120,
            "season_name": "Лето",
            "season_year": 2026,
        },
    )

    archive_admin = SeasonArchiveAdmin(SeasonArchive, admin.site)
    assert archive_admin.list_display_links is None

    archive_url = reverse("admin:tournaments_seasonarchive_changelist")
    resp = client.get(archive_url, secure=True)
    assert resp.status_code == 200
    html = resp.content.decode()
    assert "Зал славы (итоги завершённых сезонов)" in html
    assert "Зима 2026" in html
    assert "1 место" in html
    assert "2 место" in html
    assert reverse("admin:users_player_change", args=[p1.pk]) in html

    points_resp = client.get(
        reverse("admin:tournaments_seasonpoints_changelist"), secure=True
    )
    assert points_resp.status_code == 200
    assert "Профиль игрока →" in points_resp.content.decode()

    # Проверка совместимости ClubTournamentAdmin (наследует TournamentAdmin, но без навигации платформенных турниров)
    club = make_club(slug="compat-admin-club")
    club_tournament = make_tournament(
        slug="compat-club-cup", name="Клубный Кубок", club=club
    )
    club_list_resp = client.get(
        reverse("admin:clubs_clubtournament_changelist"), secure=True
    )
    assert club_list_resp.status_code == 200
    club_list_html = club_list_resp.content.decode()
    assert "Клубный Кубок" in club_list_html
    assert 'aria-label="Навигация раздела Турниры"' not in club_list_html

    club_change_resp = client.get(
        reverse("admin:clubs_clubtournament_change", args=[club_tournament.pk]),
        secure=True,
    )
    assert club_change_resp.status_code == 200
    assert "Операционное управление турниром" in club_change_resp.content.decode()
