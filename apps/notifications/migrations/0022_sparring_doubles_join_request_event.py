"""Событие нового отклика на командный или парный спарринг."""

from typing import Any

from django.db import migrations

ROWS = [
    {
        "key": "sparring.doubles_join_requested",
        "title": "Отклик на командный или парный спарринг",
        "description": (
            "Автор заявки на командный спарринг или парный матч 2×2 получил новый "
            "отклик от игрока или пары. Текст содержит публичные имена участников "
            "отклика и целевую команду, без контактов. Источник push: inbox. "
            "Производители: apps.sparring.doubles_services:create_join_request, "
            "apps.telegram_bot.notifications:notify_doubles_join_requested"
        ),
    },
]


def seed(apps: Any, schema_editor: Any) -> None:
    """Добавляет политику каналов, не перезаписывая существующие настройки."""
    policies = apps.get_model("notifications", "EventPolicy").objects.using(
        schema_editor.connection.alias
    )
    for row in ROWS:
        policies.get_or_create(
            key=row["key"],
            defaults={
                "title": row["title"],
                "group": "Спарринги",
                "description": row["description"],
                "email_enabled": True,
                "push_enabled": True,
                "inbox_enabled": True,
            },
        )


class Migration(migrations.Migration):
    """Регистрирует уведомление автору о новом отклике на спарринг."""

    dependencies = [("notifications", "0021_broadcast_audience_database_defaults")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
