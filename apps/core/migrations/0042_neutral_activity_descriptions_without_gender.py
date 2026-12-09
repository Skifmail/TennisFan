"""Нейтральные формы глаголов в записях ленты активности для игроков без указанного пола."""

from django.db import migrations

_VERB_TRIPLETS = (
    ("Зарегистрировался", "Зарегистрировалась", "Зарегистрировал(ся/ась)"),
    ("Внёс", "Внесла", "Внёс(ла)"),
    ("Подтвердил", "Подтвердила", "Подтвердил(а)"),
    ("Отклонил", "Отклонила", "Отклонил(а)"),
    ("Создал", "Создала", "Создал(а)"),
    ("Откликнулся", "Откликнулась", "Откликнул(ся/ась)"),
    ("Одобрил", "Одобрила", "Одобрил(а)"),
    ("Пригласил", "Пригласила", "Пригласил(а)"),
    ("Подал", "Подала", "Подал(а)"),
    ("Вступил", "Вступила", "Вступил(а)"),
    ("Опубликовал", "Опубликовала", "Опубликовал(а)"),
    ("Записался", "Записалась", "Записал(ся/ась)"),
    ("Оставил", "Оставила", "Оставил(а)"),
    ("Отменил", "Отменила", "Отменил(а)"),
    ("Добавил", "Добавила", "Добавил(а)"),
)

_SKIP_EVENT_TYPES = {
    "admin_announcement",
    "payment_subscription",
    "payment_club_plan",
    "payment_club_fee",
    "payment_tournament",
    "payment_donation",
}


def _replace_leading(text: str, source: str, target: str) -> str | None:
    if text == source:
        return target
    prefix = f"{source} "
    if text.startswith(prefix):
        return f"{target}{text[len(source) :]}"
    return None


def _to_neutral(description: str) -> str:
    """Заменить ведущий глагол мужского/женского рода на форму со скобками."""
    for male_verb, female_verb, neutral_verb in _VERB_TRIPLETS:
        for source in (male_verb, female_verb):
            replaced = _replace_leading(description, source, neutral_verb)
            if replaced is not None:
                return replaced
    replaced = _replace_leading(description, "Внес", "Внёс(ла)")
    if replaced is not None:
        return replaced
    return description


def fix_unspecified_gender_activity_descriptions(apps, schema_editor) -> None:
    """Обновить описания событий для пользователей, у которых не указан пол."""
    PlatformActivityEvent = apps.get_model("core", "PlatformActivityEvent")
    Player = apps.get_model("users", "Player")

    known_gender_user_ids = set(
        Player.objects.filter(
            is_bye=False,
            gender__in=["male", "female"],
        ).values_list("user_id", flat=True)
    )

    events = PlatformActivityEvent.objects.exclude(event_type__in=_SKIP_EVENT_TYPES)
    if known_gender_user_ids:
        events = events.exclude(actor_id__in=known_gender_user_ids)

    to_update = []
    for event in events.iterator(chunk_size=1000):
        current = event.description or ""
        updated = _to_neutral(current)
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
    """Нейтральные глаголы в исторических событиях ленты при неуказанном поле."""

    dependencies = [
        ("core", "0041_fix_activity_descriptions_by_gender"),
    ]

    operations = [
        migrations.RunPython(fix_unspecified_gender_activity_descriptions, noop),
    ]
