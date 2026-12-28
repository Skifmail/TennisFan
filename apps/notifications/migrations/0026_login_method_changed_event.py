"""Событие письма владельцу об изменении способа входа."""

from typing import Any

from django.db import migrations

ROWS = [
    {
        "key": "account.login_method_changed",
        "title": "Способ входа изменён",
        "description": (
            "Изменён email или подключена соцсеть. Письмо получает прежний "
            "адрес владельца. Источник push: email. Производитель: "
            "apps.core.email_service:send_login_method_changed_email"
        ),
    },
]


def seed(apps: Any, schema_editor: Any) -> None:
    """Добавляет политику каналов по образцу письма о смене телефона."""
    policies = apps.get_model("notifications", "EventPolicy").objects.using(
        schema_editor.connection.alias
    )
    sample = policies.filter(key="account.phone_changed").first()
    for row in ROWS:
        policies.get_or_create(
            key=row["key"],
            defaults={
                "title": row["title"],
                "group": "Аккаунт и безопасность",
                "description": row["description"],
                "email_enabled": True,
                "push_enabled": bool(sample and sample.push_enabled),
                "inbox_enabled": bool(sample and sample.inbox_enabled),
            },
        )


class Migration(migrations.Migration):
    """Регистрирует событие изменения способа входа."""

    dependencies = [
        ("notifications", "0025_tournament_postpayment_cancelled_event"),
    ]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
