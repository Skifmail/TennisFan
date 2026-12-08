"""Событие напоминания администраторам перезвонить игроку по турниру."""

from typing import Any

from django.db import migrations

ROWS = [
    {
        "key": "tournament.crm_callback_reminder",
        "title": "Напоминание перезвонить игроку",
        "description": (
            "Наступила дата запланированного перезвона игроку по турниру из CRM. "
            "Отправляется администраторам в ЛК, push и на email с телефоном для быстрого звонка. "
            "Источник push: inbox. Производитель: apps.tournaments.crm_service:_notify_admins_callback_due"
        ),
    },
]


def seed(apps: Any, schema_editor: Any) -> None:
    """Добавляет политику каналов для напоминания о перезвоне."""
    policies = apps.get_model("notifications", "EventPolicy").objects.using(
        schema_editor.connection.alias
    )
    for row in ROWS:
        policies.get_or_create(
            key=row["key"],
            defaults={
                "title": row["title"],
                "group": "Турниры",
                "description": row["description"],
                "email_enabled": True,
                "push_enabled": True,
                "inbox_enabled": True,
            },
        )


class Migration(migrations.Migration):
    """Регистрирует событие напоминания о перезвоне игроку в CRM турниров."""

    dependencies = [("notifications", "0022_sparring_doubles_join_request_event")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
