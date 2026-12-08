"""Согласование рода глаголов в существующих записях ленты активности по полу игрока."""

from django.db import migrations

_VERB_PAIRS = (
    ("Зарегистрировался", "Зарегистрировалась"),
    ("Внёс", "Внесла"),
    ("Внес", "Внесла"),
    ("Подтвердил", "Подтвердила"),
    ("Отклонил", "Отклонила"),
    ("Создал", "Создала"),
    ("Откликнулся", "Откликнулась"),
    ("Одобрил", "Одобрила"),
    ("Пригласил", "Пригласила"),
    ("Подал", "Подала"),
    ("Вступил", "Вступила"),
    ("Опубликовал", "Опубликовала"),
    ("Записался", "Записалась"),
    ("Оставил", "Оставила"),
    ("Отменил", "Отменила"),
    ("Добавил", "Добавила"),
)

_SKIP_EVENT_TYPES = {
    "admin_announcement",
    "payment_subscription",
    "payment_club_plan",
    "payment_club_fee",
    "payment_tournament",
    "payment_donation",
}


def _to_female(description: str) -> str:
    """Заменить ведущий глагол мужского рода на форму женского рода."""
    for male_verb, female_verb in _VERB_PAIRS:
        if description == male_verb:
            return female_verb
        prefix = f"{male_verb} "
        if description.startswith(prefix):
            return f"{female_verb}{description[len(male_verb) :]}"
    return description


def fix_female_activity_descriptions(apps, schema_editor) -> None:
    """Исправить сохранённые описания событий в БД для игроков с женским полом."""
    PlatformActivityEvent = apps.get_model("core", "PlatformActivityEvent")
    Player = apps.get_model("users", "Player")

    female_user_ids = list(
        Player.objects.filter(is_bye=False, gender="female").values_list(
            "user_id", flat=True
        )
    )
    if not female_user_ids:
        return

    events = PlatformActivityEvent.objects.filter(actor_id__in=female_user_ids).exclude(
        event_type__in=_SKIP_EVENT_TYPES
    )

    to_update = []
    for event in events.iterator(chunk_size=1000):
        current = event.description or ""
        updated = _to_female(current)
        if updated != current:
            event.description = updated[:500]
            to_update.append(event)

    if to_update:
        PlatformActivityEvent.objects.bulk_update(
            to_update,
            ["description"],
            batch_size=500,
        )


def noop(apps, schema_editor) -> None:
    """Обратная миграция не требуется."""


class Migration(migrations.Migration):
    """Обновление рода глаголов в исторических событиях ленты для игроков-женщин."""

    dependencies = [
        ("core", "0040_technicalworksbanner"),
        ("users", "0015_player_is_bye"),
    ]

    operations = [
        migrations.RunPython(fix_female_activity_descriptions, noop),
    ]
