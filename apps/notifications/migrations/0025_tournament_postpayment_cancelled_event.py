"""Событие уведомления игрока об остановке окна постоплаты турнира."""

from typing import Any

from django.db import migrations

ROWS = [
    {
        "key": "tournament.postpayment_cancelled",
        "title": "Окно оплаты турнира остановлено",
        "description": (
            "Администратор приостановил открытое окно сбора постоплаты турнира. "
            "Отправляется участникам с активными счетами в ЛК, push и на email, чтобы не оплачивали устаревшую ссылку. "
            "Источник push: inbox. Производитель: apps.tournaments.postpayment:cancel_postpayment_window"
        ),
    },
]


def seed(apps: Any, schema_editor: Any) -> None:
    """Добавляет политику каналов для уведомления об остановке окна постоплаты турнира."""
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
    """Регистрирует событие остановки окна постоплаты турнира."""

    dependencies = [
        ("notifications", "0024_tournament_added_by_admin_event"),
    ]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
