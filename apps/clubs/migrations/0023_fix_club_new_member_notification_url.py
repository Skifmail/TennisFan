"""Исправляет ссылку в уже созданных уведомлениях о новых участниках клуба."""

from django.db import migrations
from django.db.models import Q

LEGACY_URL = "/users/notifications/"
FALLBACK_URL = "/club/my/clubs/"


def forwards(apps, schema_editor):
    """Направляет старые уведомления о новом участнике в список участников клуба.

    Args:
        apps: Исторические модели миграции.
        schema_editor: Текущее подключение схемы.
    """
    alias = schema_editor.connection.alias
    Notification = apps.get_model("users", "Notification")
    ClubMember = apps.get_model("clubs", "ClubMember")

    notes = list(
        Notification.objects.using(alias)
        .filter(
            Q(event_key="club.new_member")
            | Q(message__startswith="Новый участник клуба."),
            url__in=["", LEGACY_URL],
        )
        .only("pk", "user_id", "url")
    )
    if not notes:
        return

    user_ids = {note.user_id for note in notes}
    admin_slugs: dict[int, list[str]] = {}
    for user_id, slug in (
        ClubMember.objects.using(alias)
        .filter(user_id__in=user_ids, role="admin", status="active")
        .values_list("user_id", "club__slug")
    ):
        admin_slugs.setdefault(user_id, []).append(slug)

    to_update = []
    for note in notes:
        slugs = admin_slugs.get(note.user_id, [])
        if len(slugs) == 1 and slugs[0]:
            note.url = f"/club/{slugs[0]}/members/"
        else:
            note.url = FALLBACK_URL
        to_update.append(note)

    Notification.objects.using(alias).bulk_update(to_update, ["url"])


def backwards(apps, schema_editor):
    """Возвращает прежнюю ссылку на ленту уведомлений.

    Args:
        apps: Исторические модели миграции.
        schema_editor: Текущее подключение схемы.
    """
    alias = schema_editor.connection.alias
    Notification = apps.get_model("users", "Notification")
    Notification.objects.using(alias).filter(
        event_key="club.new_member",
    ).filter(
        Q(url=FALLBACK_URL)
        | (Q(url__startswith="/club/") & Q(url__endswith="/members/"))
    ).update(url=LEGACY_URL)


class Migration(migrations.Migration):
    """Обновляет ссылку в уже созданных уведомлениях о новых участниках клуба."""

    dependencies = [
        ("clubs", "0022_club_admin_assigned_audit"),
        ("users", "0040_notification_event_key_notification_is_visible"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
