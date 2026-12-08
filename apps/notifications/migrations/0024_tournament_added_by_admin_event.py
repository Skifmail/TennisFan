"""Событие уведомления игрока о добавлении в турнир администратором."""

from typing import Any

from django.db import migrations

ROWS = [
    {
        "key": "tournament.added_by_admin",
        "title": "Добавление в турнир администратором",
        "description": (
            "Администратор добавил игрока в список участников турнира через админ-панель. "
            "Отправляется игроку после сохранения карточки турнира в ЛК, push и на email. "
            "Источник push: inbox. Производитель: apps.tournaments.crm_service:notify_players_added_by_admin"
        ),
    },
]


def seed(apps: Any, schema_editor: Any) -> None:
    """Добавляет политику каналов для уведомления о добавлении в турнир администратором."""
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
    """Регистрирует событие добавления игрока в турнир администратором."""

    dependencies = [
        ("notifications", "0023_tournament_crm_callback_reminder_event"),
    ]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
