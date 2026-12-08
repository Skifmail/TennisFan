"""Сервис CRM-взаимодействий с игроками в турнирах и напоминаний о перезвонах."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, cast

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags
from loguru import logger

from apps.notifications.infrastructure.email import EventEmail as EmailMultiAlternatives
from apps.notifications.services import create_notification
from apps.tournaments.models import (
    DECLINED_OUTREACH_STATUSES,
    POSSIBLE_OUTREACH_STATUSES,
    Tournament,
    TournamentOutreachActionType,
    TournamentOutreachLog,
    TournamentOutreachStatus,
    TournamentPlayerOutreach,
)
from apps.tournaments.postpayment import phone_to_tel_href
from apps.users.models import Player, User

VALID_OUTREACH_STATUSES: frozenset[str] = frozenset(
    {"", *(choice[0] for choice in TournamentOutreachStatus.choices)}
)


def outreach_status_options() -> list[dict[str, str]]:
    """Вернуть список доступных статусов для виджета выбора участников турнира."""
    options = [
        {"value": "", "label": "Без статуса", "bucket": "available"},
    ]
    for code, label in TournamentOutreachStatus.choices:
        if code == TournamentOutreachStatus.PARTICIPATING:
            bucket = "selected"
        elif code in POSSIBLE_OUTREACH_STATUSES:
            bucket = "possible"
        elif code in DECLINED_OUTREACH_STATUSES:
            bucket = "declined"
        else:
            bucket = "available"
        options.append({"value": code, "label": label, "bucket": bucket})
    return options


def _format_local_date(dt: datetime | None) -> str:
    """Форматировать дату звонка в короткий вид ``DD.MM.YYYY``."""
    if dt is None:
        return ""
    return str(timezone.localtime(dt).strftime("%d.%m.%Y"))


def _format_local_datetime(dt: datetime | None) -> str:
    """Форматировать дату и время звонка в вид ``DD.MM.YYYY HH:MM``."""
    if dt is None:
        return ""
    return str(timezone.localtime(dt).strftime("%d.%m.%Y %H:%M"))


def serialize_outreach(record: TournamentPlayerOutreach) -> dict[str, Any]:
    """Сериализовать состояние прозвона игрока по турниру для JS-виджета.

    Args:
        record: Запись состояния коммуникации по турниру и игроку.

    Returns:
        dict[str, Any]: Словарь с текущим статусом, датой перезвона, заметкой и звонком.
    """
    return {
        "player_id": record.player_id,
        "status": record.status or "",
        "status_label": record.get_status_display() if record.status else "",
        "bucket": record.bucket,
        "callback_date": (
            record.callback_date.isoformat() if record.callback_date else ""
        ),
        "callback_date_label": (
            record.callback_date.strftime("%d.%m.%Y") if record.callback_date else ""
        ),
        "note": record.note or "",
        "last_called_at": (
            record.last_called_at.isoformat() if record.last_called_at else ""
        ),
        "last_called_label": _format_local_date(record.last_called_at),
        "last_called_full": _format_local_datetime(record.last_called_at),
    }


def serialize_tournament_outreach_map(
    tournament: Tournament,
) -> dict[str, dict[str, Any]]:
    """Собрать карту CRM-состояний игроков для конкретного турнира.

    Args:
        tournament: Турнир, открытый в админ-панели.

    Returns:
        dict[str, dict[str, Any]]: Словарь ``str(player_id) -> payload``.
    """
    if not tournament.pk:
        return {}
    records = TournamentPlayerOutreach.objects.filter(tournament=tournament).only(
        "player_id",
        "status",
        "callback_date",
        "note",
        "last_called_at",
    )
    return {str(record.player_id): serialize_outreach(record) for record in records}


def _parse_iso_date(raw: Any) -> date | None:
    """Преобразовать строку ``YYYY-MM-DD`` в ``date`` либо ``None``."""
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(
            "Некорректный формат даты перезвона. Используйте ГГГГ-ММ-ДД."
        ) from exc


@transaction.atomic
def record_player_call(
    tournament: Tournament,
    player: Player,
    *,
    actor: User | None = None,
    called_at: datetime | None = None,
) -> TournamentPlayerOutreach:
    """Зафиксировать звонок игроку в рамках турнира и записать событие в CRM-журнал.

    Args:
        tournament: Турнир, из карточки которого выполнен звонок.
        player: Игрок, которому звонил администратор.
        actor: Администратор, нажавший «Позвонить».
        called_at: Время звонка (по умолчанию текущее).

    Returns:
        TournamentPlayerOutreach: Обновлённая запись состояния.
    """
    now = called_at or timezone.now()
    record, _ = TournamentPlayerOutreach.objects.get_or_create(
        tournament=tournament,
        player=player,
    )
    record.last_called_at = now
    record.last_called_by = actor
    record.updated_by = actor
    record.save(
        update_fields=["last_called_at", "last_called_by", "updated_by", "updated_at"]
    )
    TournamentOutreachLog.objects.create(
        outreach=record,
        tournament=tournament,
        player=player,
        action_type=TournamentOutreachActionType.CALL,
        status_after=record.status,
        callback_date=record.callback_date,
        note="",
        actor=actor,
    )
    return cast(TournamentPlayerOutreach, record)


@transaction.atomic
def update_player_outreach(
    tournament: Tournament,
    player: Player,
    *,
    actor: User | None = None,
    status: str | None = None,
    callback_date: date | str | None = None,
    callback_date_provided: bool = False,
    note: str | None = None,
) -> TournamentPlayerOutreach:
    """Обновить статус, дату перезвона и/или заметку по игроку в рамках турнира.

    Args:
        tournament: Турнир, к которому относится запись.
        player: Игрок.
        actor: Администратор, вносящий изменение.
        status: Новый статус (если передан).
        callback_date: Новая дата перезвона (если передана).
        callback_date_provided: Флаг, что дата перезвона явно передана в запросе.
        note: Новый текст заметки (если передан).

    Returns:
        TournamentPlayerOutreach: Сохранённая запись состояния.

    Raises:
        ValueError: Если передан неизвестный статус или невалидная дата.
    """
    record, _ = TournamentPlayerOutreach.objects.get_or_create(
        tournament=tournament,
        player=player,
    )
    prev_status = record.status
    prev_callback_date = record.callback_date
    prev_note = record.note

    status_changed = False
    callback_changed = False
    note_changed = False

    if status is not None:
        cleaned_status = status.strip()
        if cleaned_status not in VALID_OUTREACH_STATUSES:
            raise ValueError("Неизвестный статус взаимодействия с игроком.")
        if cleaned_status != record.status:
            record.status = cleaned_status
            status_changed = True
        if cleaned_status != TournamentOutreachStatus.CALLBACK:
            if record.callback_date is not None:
                record.callback_date = None
                callback_changed = True
            record.callback_reminder_sent_at = None

    if callback_date_provided or callback_date is not None:
        parsed_date = _parse_iso_date(callback_date)
        if record.status != TournamentOutreachStatus.CALLBACK:
            parsed_date = None
        if parsed_date != record.callback_date:
            record.callback_date = parsed_date
            record.callback_reminder_sent_at = None
            callback_changed = True
    elif status_changed and record.status == TournamentOutreachStatus.CALLBACK:
        record.callback_reminder_sent_at = None

    if note is not None:
        cleaned_note = note.strip()
        if cleaned_note != record.note:
            record.note = cleaned_note
            note_changed = True

    if status_changed or callback_changed or note_changed:
        record.updated_by = actor
        record.save()

    if (
        callback_changed
        and record.status == TournamentOutreachStatus.CALLBACK
        and record.callback_date
    ):
        TournamentOutreachLog.objects.create(
            outreach=record,
            tournament=tournament,
            player=player,
            action_type=TournamentOutreachActionType.CALLBACK_SCHEDULED,
            status_after=record.status,
            callback_date=record.callback_date,
            note=record.note if note_changed else "",
            actor=actor,
        )
    elif status_changed and prev_status != record.status:
        TournamentOutreachLog.objects.create(
            outreach=record,
            tournament=tournament,
            player=player,
            action_type=TournamentOutreachActionType.STATUS_CHANGE,
            status_after=record.status,
            callback_date=record.callback_date,
            note=record.note if note_changed else "",
            actor=actor,
        )
    elif note_changed and prev_note != record.note:
        TournamentOutreachLog.objects.create(
            outreach=record,
            tournament=tournament,
            player=player,
            action_type=TournamentOutreachActionType.NOTE_UPDATE,
            status_after=record.status,
            callback_date=record.callback_date,
            note=record.note,
            actor=actor,
        )
    elif callback_changed and prev_callback_date != record.callback_date:
        TournamentOutreachLog.objects.create(
            outreach=record,
            tournament=tournament,
            player=player,
            action_type=TournamentOutreachActionType.STATUS_CHANGE,
            status_after=record.status,
            callback_date=record.callback_date,
            note="",
            actor=actor,
        )

    return cast(TournamentPlayerOutreach, record)


@transaction.atomic
def log_participant_membership_changes(
    tournament: Tournament,
    *,
    added_player_ids: set[int],
    removed_player_ids: set[int],
    actor: User | None = None,
) -> None:
    """Записать в CRM-историю добавление или удаление игроков из участников турнира.

    Args:
        tournament: Турнир, в котором изменился состав участников.
        added_player_ids: Множество ID добавленных игроков.
        removed_player_ids: Множество ID убранных игроков.
        actor: Администратор, сохранивший форму турнира.
    """
    if not added_player_ids and not removed_player_ids:
        return

    all_ids = added_player_ids | removed_player_ids
    outreach_by_player = {
        rec.player_id: rec
        for rec in TournamentPlayerOutreach.objects.filter(
            tournament=tournament,
            player_id__in=all_ids,
        )
    }

    logs: list[TournamentOutreachLog] = []
    for player_id in sorted(added_player_ids):
        rec = outreach_by_player.get(player_id)
        logs.append(
            TournamentOutreachLog(
                outreach=rec,
                tournament=tournament,
                player_id=player_id,
                action_type=TournamentOutreachActionType.ADDED_PARTICIPANT,
                status_after=rec.status if rec else "",
                callback_date=rec.callback_date if rec else None,
                note="",
                actor=actor,
            )
        )
    for player_id in sorted(removed_player_ids):
        rec = outreach_by_player.get(player_id)
        logs.append(
            TournamentOutreachLog(
                outreach=rec,
                tournament=tournament,
                player_id=player_id,
                action_type=TournamentOutreachActionType.REMOVED_PARTICIPANT,
                status_after=rec.status if rec else "",
                callback_date=rec.callback_date if rec else None,
                note="",
                actor=actor,
            )
        )
    if logs:
        TournamentOutreachLog.objects.bulk_create(logs)


@transaction.atomic
def mark_players_participating(
    tournament: Tournament,
    player_ids: set[int] | list[int] | tuple[int, ...],
    *,
    actor: User | None = None,
) -> int:
    """Автоматически проставить статус «Участвует» добавленным в турнир игрокам.

    Args:
        tournament: Турнир, в который добавлены игроки.
        player_ids: Идентификаторы добавленных игроков.
        actor: Администратор (если добавлено вручную в админке).

    Returns:
        int: Количество обновлённых или созданных CRM-записей.
    """
    ids = {int(pid) for pid in player_ids if pid}
    if not ids or not tournament.pk:
        return 0

    players = list(Player.objects.filter(pk__in=ids, is_bye=False))
    if not players:
        return 0

    updated = 0
    for player in players:
        record, created = TournamentPlayerOutreach.objects.get_or_create(
            tournament=tournament,
            player=player,
            defaults={
                "status": TournamentOutreachStatus.PARTICIPATING,
                "updated_by": actor,
            },
        )
        if created:
            updated += 1
            continue
        changed_fields: list[str] = []
        if record.status != TournamentOutreachStatus.PARTICIPATING:
            record.status = TournamentOutreachStatus.PARTICIPATING
            changed_fields.append("status")
        if record.callback_date is not None:
            record.callback_date = None
            changed_fields.append("callback_date")
        if record.callback_reminder_sent_at is not None:
            record.callback_reminder_sent_at = None
            changed_fields.append("callback_reminder_sent_at")
        if actor is not None and record.updated_by_id != actor.pk:
            record.updated_by = actor
            changed_fields.append("updated_by")
        if changed_fields:
            changed_fields.append("updated_at")
            record.save(update_fields=changed_fields)
            updated += 1
    return updated


@transaction.atomic
def clear_participating_status(
    tournament: Tournament,
    player_ids: set[int] | list[int] | tuple[int, ...],
    *,
    actor: User | None = None,
) -> int:
    """Сбросить статус «Участвует» у игроков, удалённых из участников турнира."""
    ids = {int(pid) for pid in player_ids if pid}
    if not ids or not tournament.pk:
        return 0
    update_kwargs: dict[str, Any] = {
        "status": "",
        "updated_at": timezone.now(),
    }
    if actor is not None:
        update_kwargs["updated_by"] = actor
    return int(
        TournamentPlayerOutreach.objects.filter(
            tournament=tournament,
            player_id__in=ids,
            status=TournamentOutreachStatus.PARTICIPATING,
        ).update(**update_kwargs)
    )


@transaction.atomic
def apply_pending_outreach_payload(
    tournament: Tournament,
    payload: dict[str, Any],
    *,
    actor: User | None = None,
) -> int:
    """Применить отложенные CRM-действия, сделанные при создании нового турнира.

    Args:
        tournament: Только что сохранённый турнир.
        payload: Словарь ``player_id -> {status, callback_date, note, called_at}``.
        actor: Администратор, создавший турнир.

    Returns:
        int: Количество обработанных игроков.
    """
    if not isinstance(payload, dict) or not payload:
        return 0

    player_ids: list[int] = []
    for key in payload:
        try:
            player_ids.append(int(key))
        except (TypeError, ValueError):
            continue
    if not player_ids:
        return 0

    players_by_id = Player.objects.in_bulk(player_ids)
    processed = 0
    for key, item in payload.items():
        if not isinstance(item, dict):
            continue
        try:
            player_id = int(key)
        except (TypeError, ValueError):
            continue
        player = players_by_id.get(player_id)
        if player is None:
            continue

        called_at_raw = item.get("last_called_at")
        if called_at_raw:
            try:
                parsed_called = datetime.fromisoformat(str(called_at_raw))
                if timezone.is_naive(parsed_called):
                    parsed_called = timezone.make_aware(parsed_called)
            except ValueError:
                parsed_called = timezone.now()
            record_player_call(tournament, player, actor=actor, called_at=parsed_called)

        status_val = item.get("status")
        note_val = item.get("note")
        callback_val = item.get("callback_date")
        if status_val is not None or note_val is not None or callback_val:
            try:
                update_player_outreach(
                    tournament,
                    player,
                    actor=actor,
                    status=str(status_val) if status_val is not None else None,
                    callback_date=callback_val,
                    callback_date_provided="callback_date" in item,
                    note=str(note_val) if note_val is not None else None,
                )
            except ValueError as exc:
                logger.warning(
                    "Пропуск некорректных CRM-данных для игрока {} при создании турнира {}: {}",
                    player_id,
                    tournament.pk,
                    exc,
                )
        processed += 1
    return processed


def _site_base_url() -> str:
    """Вернуть базовый URL платформы без завершающего слеша."""
    raw = (getattr(settings, "TELEGRAM_BOT_SITE_BASE_URL", "") or "").strip()
    if raw:
        return raw.rstrip("/")
    domain = getattr(settings, "SITE_DOMAIN", "tennisfan.ru")
    return f"https://{domain}"


def _active_admin_users() -> list[User]:
    """Вернуть всех активных администраторов и сотрудников платформы."""
    return list(
        User.objects.filter(is_active=True)
        .filter(Q(is_staff=True) | Q(is_superuser=True))
        .order_by("id")
    )


def _send_callback_reminder_email(
    record: TournamentPlayerOutreach,
    admins: list[User],
) -> None:
    """Отправить администраторам письмо с напоминанием перезвонить игроку."""
    recipient_emails: list[str] = []
    for admin_user in admins:
        email = (admin_user.email or "").strip()
        if email and email not in recipient_emails:
            recipient_emails.append(email)
    fallback_email = (getattr(settings, "ADMIN_NOTIFICATIONS_EMAIL", "") or "").strip()
    if fallback_email and fallback_email not in recipient_emails:
        recipient_emails.append(fallback_email)
    if not recipient_emails:
        return

    player = record.player
    player_name = player.user.get_full_name().strip() or player.user.email
    phone = (player.user.phone or "").strip()
    tel_href = phone_to_tel_href(phone)
    base_url = _site_base_url()
    tournament_url = f"{base_url}{reverse('admin:tournaments_tournament_change', args=[record.tournament_id])}"
    crm_url = (
        f"{base_url}{reverse('admin:users_playercrm_change', args=[record.player_id])}"
    )
    callback_label = (
        record.callback_date.strftime("%d.%m.%Y") if record.callback_date else ""
    )

    context = {
        "player_name": player_name,
        "player_city": player.city or "",
        "phone": phone,
        "tel_href": tel_href,
        "tournament_name": record.tournament.name,
        "callback_date": callback_label,
        "note": record.note or "",
        "tournament_url": tournament_url,
        "crm_url": crm_url,
    }
    subject = f"Напоминание перезвонить: {player_name} ({record.tournament.name})"
    html_content = render_to_string(
        "emails/tournament_crm_callback_reminder.html", context
    )
    text_content = strip_tags(html_content)
    msg = EmailMultiAlternatives(
        subject=subject,
        body=text_content,
        from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@tennisfan.ru"),
        to=recipient_emails,
        event_key="tournament.crm_callback_reminder",
        capture_event=False,
    )
    msg.attach_alternative(html_content, "text/html")
    try:
        msg.send(fail_silently=False)
    except Exception:
        logger.exception(
            "Не удалось отправить email-напоминание о перезвоне для outreach_id={}",
            record.pk,
        )


def _notify_admins_callback_due(record: TournamentPlayerOutreach) -> None:
    """Отправить уведомление о перезвоне в ЛК, push и по email всем администраторам."""
    admins = _active_admin_users()
    if not admins:
        return

    player = record.player
    player_name = player.user.get_full_name().strip() or player.user.email
    phone = (player.user.phone or "").strip()
    phone_part = f" Тел.: {phone}" if phone else ""
    note_snippet = ""
    if record.note:
        trimmed = record.note.strip().replace("\n", " ")
        if len(trimmed) > 70:
            trimmed = trimmed[:67].rstrip() + "..."
        note_snippet = f" ({trimmed})"

    message = (
        f"Напоминание: перезвоните {player_name} по турниру «{record.tournament.name}»."
        f"{phone_part}{note_snippet}"
    )[:255]
    url = reverse("admin:tournaments_tournament_change", args=[record.tournament_id])

    for admin_user in admins:
        create_notification(
            event_key="tournament.crm_callback_reminder",
            user=admin_user,
            message=message,
            url=url,
        )

    _send_callback_reminder_email(record, admins)


def send_due_callback_reminders(*, dry_run: bool = False) -> int:
    """Найти все наступившие напоминания о перезвоне и уведомить администраторов.

    Args:
        dry_run: Если True, только посчитать количество подходящих записей без отправки.

    Returns:
        int: Количество обработанных (или найденных при dry_run) напоминаний.
    """
    today = timezone.localdate()
    due_qs = (
        TournamentPlayerOutreach.objects.filter(
            status=TournamentOutreachStatus.CALLBACK,
            callback_date__lte=today,
            callback_reminder_sent_at__isnull=True,
        )
        .select_related("tournament", "player", "player__user")
        .order_by("callback_date", "id")
    )

    if dry_run:
        return int(due_qs.count())

    sent_count = 0
    due_ids = list(due_qs.values_list("pk", flat=True))
    for outreach_id in due_ids:
        with transaction.atomic():
            record = (
                TournamentPlayerOutreach.objects.select_for_update()
                .select_related("tournament", "player", "player__user")
                .filter(
                    pk=outreach_id,
                    status=TournamentOutreachStatus.CALLBACK,
                    callback_date__lte=today,
                    callback_reminder_sent_at__isnull=True,
                )
                .first()
            )
            if record is None:
                continue
            _notify_admins_callback_due(record)
            record.callback_reminder_sent_at = timezone.now()
            record.save(update_fields=["callback_reminder_sent_at", "updated_at"])
            sent_count += 1
    return sent_count


def _format_tournament_dates(tournament: Tournament) -> str:
    """Сформировать строку с датами проведения турнира."""
    if tournament.start_date and tournament.end_date:
        if tournament.start_date == tournament.end_date:
            return str(tournament.start_date.strftime("%d.%m.%Y"))
        return (
            f"{tournament.start_date.strftime('%d.%m.%Y')} — "
            f"{tournament.end_date.strftime('%d.%m.%Y')}"
        )
    if tournament.start_date:
        return str(tournament.start_date.strftime("%d.%m.%Y"))
    return ""


def _send_added_by_admin_email(
    tournament: Tournament,
    player: Player,
    *,
    tournament_url: str,
    tournament_dates: str,
) -> None:
    """Отправить игроку email-уведомление о добавлении в турнир администратором."""
    email = (player.user.email or "").strip()
    if not email:
        return

    player_name = (
        player.user.first_name.strip() or player.user.get_full_name().strip() or email
    )
    context = {
        "player_name": player_name,
        "tournament_name": tournament.name,
        "tournament_city": tournament.city or "",
        "tournament_dates": tournament_dates,
        "tournament_url": tournament_url,
    }
    subject = f"Вы добавлены в турнир «{tournament.name}»"
    html_content = render_to_string("emails/tournament_added_by_admin.html", context)
    text_content = strip_tags(html_content)
    msg = EmailMultiAlternatives(
        subject=subject,
        body=text_content,
        from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@tennisfan.ru"),
        to=[email],
        event_key="tournament.added_by_admin",
        capture_event=False,
    )
    msg.attach_alternative(html_content, "text/html")
    try:
        msg.send(fail_silently=False)
    except Exception:
        logger.exception(
            "Не удалось отправить email о добавлении в турнир {} игроку {}",
            tournament.pk,
            player.pk,
        )


def notify_players_added_by_admin(
    tournament: Tournament,
    added_player_ids: set[int],
) -> int:
    """Уведомить игроков, добавленных администратором в турнир (ЛК, push и email).

    Args:
        tournament: Сохранённый турнир.
        added_player_ids: Множество ID игроков, добавленных при сохранении формы.

    Returns:
        int: Количество уведомлённых игроков.
    """
    if not added_player_ids:
        return 0

    players = list(
        Player.objects.filter(
            pk__in=added_player_ids,
            is_bye=False,
            user__is_active=True,
        ).select_related("user")
    )
    if not players:
        return 0

    tournament_path = reverse("tournament_detail", args=[tournament.slug])
    tournament_url = f"{_site_base_url()}{tournament_path}"
    tournament_dates = _format_tournament_dates(tournament)
    date_part = f" ({tournament_dates})" if tournament_dates else ""
    message = (f"Администратор добавил вас в турнир «{tournament.name}»{date_part}.")[
        :255
    ]

    for player in players:
        create_notification(
            event_key="tournament.added_by_admin",
            user=player.user,
            message=message,
            url=tournament_path,
        )
        _send_added_by_admin_email(
            tournament,
            player,
            tournament_url=tournament_url,
            tournament_dates=tournament_dates,
        )

    return len(players)
