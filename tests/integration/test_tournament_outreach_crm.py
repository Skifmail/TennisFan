"""Интеграционные тесты CRM-прозвона участников турниров, напоминаний и общей базы CRM."""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from django.core import mail
from django.core.management import call_command
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.notifications.models import Delivery, EventPolicy, NotificationPreference
from apps.tournaments.crm_service import (
    apply_pending_outreach_payload,
    record_player_call,
    send_due_callback_reminders,
    serialize_tournament_outreach_map,
    update_player_outreach,
)
from apps.tournaments.models import (
    Tournament,
    TournamentFormat,
    TournamentOutreachActionType,
    TournamentOutreachLog,
    TournamentOutreachStatus,
    TournamentPlayerOutreach,
    TournamentStatus,
)
from apps.users.models import Notification, Player, User
from apps.users.notification_inbox import build_inbox_context


@pytest.fixture
def admin_user(db) -> User:
    """Создать активного суперпользователя-администратора."""
    return User.objects.create_superuser(
        email="crm-admin@example.com",
        password="strong-password-123",
        first_name="Анна",
        last_name="Админова",
    )


@pytest.fixture
def player_ivan(db) -> Player:
    """Создать игрока Ивана Иванова с телефоном."""
    user = User.objects.create_user(
        email="ivan.ivanov@example.com",
        password="strong-password-123",
        first_name="Иван",
        last_name="Иванов",
        phone="+7 915 250 30 57",
    )
    return Player.objects.create(
        user=user,
        city="Москва",
    )


@pytest.fixture
def tournaments_pair(db) -> tuple[Tournament, Tournament]:
    """Создать два разных турнира для проверки изоляции заметок и общей CRM."""
    today = timezone.localdate()
    t1 = Tournament.objects.create(
        name="Новогодний турнир",
        slug="novogodniy-turnir-crm-test",
        city="Москва",
        format=TournamentFormat.SINGLE_ELIMINATION,
        status=TournamentStatus.UPCOMING,
        start_date=today + timedelta(days=10),
        end_date=today + timedelta(days=12),
        entry_fee=2500,
    )
    t2 = Tournament.objects.create(
        name="Весенний кубок",
        slug="vesenniy-kubok-crm-test",
        city="Москва",
        format=TournamentFormat.SINGLE_ELIMINATION,
        status=TournamentStatus.UPCOMING,
        start_date=today + timedelta(days=40),
        end_date=today + timedelta(days=42),
        entry_fee=3000,
    )
    return t1, t2


@pytest.mark.django_db
def test_outreach_endpoints_and_per_tournament_isolation(
    admin_user: User,
    player_ivan: Player,
    tournaments_pair: tuple[Tournament, Tournament],
) -> None:
    """Звонки, статусы и заметки изолированы по турнирам, но объединены в общей CRM."""
    t1, t2 = tournaments_pair
    client = Client()
    client.force_login(admin_user)

    # 1. Звонок и заметка в Новогоднем турнире через admin AJAX endpoints
    call_url = reverse("admin:tournaments_tournament_outreach_call", args=[t1.pk])
    resp_call = client.post(
        call_url,
        data=json.dumps({"player_id": player_ivan.pk}),
        content_type="application/json",
        secure=True,
    )
    assert resp_call.status_code == 200
    call_data = resp_call.json()
    assert call_data["ok"] is True
    assert call_data["record"]["last_called_label"]

    update_url = reverse("admin:tournaments_tournament_outreach_update", args=[t1.pk])
    cb_date = (timezone.localdate() + timedelta(days=3)).isoformat()
    resp_upd = client.post(
        update_url,
        data=json.dumps(
            {
                "player_id": player_ivan.pk,
                "status": TournamentOutreachStatus.CALLBACK,
                "callback_date": cb_date,
                "note": "Сказал что подумает до пятницы",
            }
        ),
        content_type="application/json",
        secure=True,
    )
    assert resp_upd.status_code == 200
    upd_data = resp_upd.json()
    assert upd_data["ok"] is True
    assert upd_data["record"]["status"] == TournamentOutreachStatus.CALLBACK
    assert upd_data["record"]["bucket"] == "possible"
    assert upd_data["record"]["callback_date"] == cb_date
    assert upd_data["record"]["note"] == "Сказал что подумает до пятницы"

    # 2. Во втором турнире (Весенний кубок) игрок ещё не прозвонен и не имеет заметок
    map_t1 = serialize_tournament_outreach_map(t1)
    map_t2 = serialize_tournament_outreach_map(t2)
    assert str(player_ivan.pk) in map_t1
    assert str(player_ivan.pk) not in map_t2

    # 3. Ставим во втором турнире статус «Отказался» и другую заметку
    update_player_outreach(
        t2,
        player_ivan,
        actor=admin_user,
        status=TournamentOutreachStatus.DECLINED,
        note="Не сможет в эти даты — уезжает в отпуск",
    )
    map_t1_after = serialize_tournament_outreach_map(t1)
    map_t2_after = serialize_tournament_outreach_map(t2)
    assert map_t1_after[str(player_ivan.pk)]["note"] == "Сказал что подумает до пятницы"
    assert map_t1_after[str(player_ivan.pk)]["bucket"] == "possible"
    assert (
        map_t2_after[str(player_ivan.pk)]["note"]
        == "Не сможет в эти даты — уезжает в отпуск"
    )
    assert map_t2_after[str(player_ivan.pk)]["bucket"] == "declined"

    # 4. Проверяем страницу редактирования турнира — содержит JSON-конфиг только этого турнира
    change_t1 = client.get(
        reverse("admin:tournaments_tournament_change", args=[t1.pk]),
        secure=True,
    )
    assert change_t1.status_code == 200
    html_t1 = change_t1.content.decode("utf-8")
    marker = '<script id="tournament-outreach-payload" type="application/json">'
    assert marker in html_t1
    raw_json = html_t1.split(marker, 1)[1].split("</script>", 1)[0]
    embedded = json.loads(raw_json)
    assert embedded["tournament_id"] == t1.pk
    assert (
        embedded["records"][str(player_ivan.pk)]["note"]
        == "Сказал что подумает до пятницы"
    )
    assert "Не сможет в эти даты" not in raw_json

    # 5. Открываем общую CRM базу клиентов в разделе «Пользователи» — видим ОБА турнира и всю историю
    crm_list_resp = client.get(
        reverse("admin:users_playercrm_changelist"),
        secure=True,
    )
    assert crm_list_resp.status_code == 200
    assert "Иван Иванов" in crm_list_resp.content.decode("utf-8")

    crm_detail_resp = client.get(
        reverse("admin:users_playercrm_change", args=[player_ivan.pk]),
        secure=True,
    )
    assert crm_detail_resp.status_code == 200
    crm_html = crm_detail_resp.content.decode("utf-8")
    assert "Новогодний турнир" in crm_html
    assert "Весенний кубок" in crm_html
    assert "Сказал что подумает до пятницы" in crm_html
    assert "Не сможет в эти даты — уезжает в отпуск" in crm_html
    assert "tel:+79152503057" in crm_html

    # В журнале зафиксированы все события
    actions = list(
        TournamentOutreachLog.objects.filter(player=player_ivan).values_list(
            "action_type", flat=True
        )
    )
    assert TournamentOutreachActionType.CALL in actions
    assert TournamentOutreachActionType.CALLBACK_SCHEDULED in actions
    assert TournamentOutreachActionType.STATUS_CHANGE in actions


@pytest.mark.django_db
def test_apply_pending_outreach_payload_for_new_tournament(
    admin_user: User,
    player_ivan: Player,
    tournaments_pair: tuple[Tournament, Tournament],
) -> None:
    """Отложенные CRM-действия при создании нового турнира корректно сохраняются."""
    t1, _ = tournaments_pair
    tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
    payload = {
        str(player_ivan.pk): {
            "last_called_at": timezone.now().isoformat(),
            "status": TournamentOutreachStatus.CALLBACK,
            "callback_date": tomorrow,
            "note": "Уточнить завтра вечером",
        }
    }
    count = apply_pending_outreach_payload(t1, payload, actor=admin_user)
    assert count == 1

    rec = TournamentPlayerOutreach.objects.get(tournament=t1, player=player_ivan)
    assert rec.status == TournamentOutreachStatus.CALLBACK
    assert rec.callback_date == date.fromisoformat(tomorrow)
    assert rec.note == "Уточнить завтра вечером"
    assert rec.last_called_at is not None


@pytest.mark.django_db
@override_settings(
    NOTIFICATION_CENTER_ENABLED=True,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
def test_callback_reminders_send_email_inbox_and_push_with_tel_link(
    admin_user: User,
    player_ivan: Player,
    tournaments_pair: tuple[Tournament, Tournament],
) -> None:
    """В дату перезвона админам уходят ЛК-уведомление, push и email с телефоном, без дублей."""
    t1, _ = tournaments_pair
    EventPolicy.objects.update_or_create(
        key="tournament.crm_callback_reminder",
        defaults={
            "title": "Напоминание перезвонить игроку",
            "group": "Турниры",
            "email_enabled": True,
            "push_enabled": True,
            "inbox_enabled": True,
        },
    )
    NotificationPreference.objects.update_or_create(
        user=admin_user,
        defaults={"push_enabled": True, "email_enabled": True},
    )

    today = timezone.localdate()
    record_player_call(t1, player_ivan, actor=admin_user)
    update_player_outreach(
        t1,
        player_ivan,
        actor=admin_user,
        status=TournamentOutreachStatus.CALLBACK,
        callback_date=today,
        note="Ждёт подтверждения расписания",
    )

    # Dry-run не отправляет ничего
    assert send_due_callback_reminders(dry_run=True) == 1
    assert (
        Notification.objects.filter(
            user=admin_user, event_key="tournament.crm_callback_reminder"
        ).count()
        == 0
    )

    # Боевой запуск через management-команду
    mail.outbox.clear()
    call_command("send_tournament_callback_reminders")

    # 1. Уведомление в ЛК создано и содержит кнопку быстрого звонка tel:
    notes = list(
        Notification.objects.filter(
            user=admin_user, event_key="tournament.crm_callback_reminder"
        )
    )
    assert len(notes) == 1
    assert "Иван Иванов" in notes[0].message
    assert "+7 915 250 30 57" in notes[0].message

    inbox_ctx = build_inbox_context(notes, {notes[0].pk})
    assert inbox_ctx["inbox_cards"][0].call_href == "tel:+79152503057"
    assert "+7 915 250 30 57" in inbox_ctx["inbox_cards"][0].call_label

    # 2. Push-задание поставлено в очередь
    assert Delivery.objects.filter(
        user=admin_user,
        event_key="tournament.crm_callback_reminder",
        channel="push",
    ).exists()

    # 3. Email отправлен администратору с кликабельной tel:-ссылкой и заметкой
    admin_emails = [m for m in mail.outbox if admin_user.email in m.to]
    assert len(admin_emails) == 1
    sent_email = admin_emails[0]
    html_alt = next(
        (body for body, mimetype in sent_email.alternatives if mimetype == "text/html"),
        "",
    )
    assert "tel:+79152503057" in html_alt
    assert "Ждёт подтверждения расписания" in html_alt

    # 4. Повторный запуск не создаёт дублей
    assert send_due_callback_reminders() == 0

    # 5. Перенос даты перезвона сбрасывает флаг отправки, чтобы новое напоминание пришло
    update_player_outreach(
        t1,
        player_ivan,
        actor=admin_user,
        status=TournamentOutreachStatus.CALLBACK,
        callback_date=today - timedelta(days=1),
        callback_date_provided=True,
    )
    rec = TournamentPlayerOutreach.objects.get(tournament=t1, player=player_ivan)
    assert rec.callback_reminder_sent_at is None
    assert send_due_callback_reminders() == 1
