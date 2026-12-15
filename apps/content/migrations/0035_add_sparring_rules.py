"""Раздел «Правила спаррингов» на странице правил и в админке."""

from django.db import migrations

from apps.content.rules_defaults import get_default_rules_body


def add_sparring_rules(apps, schema_editor):
    """Создать редактируемый раздел правил спаррингов, если его ещё нет."""
    RulesSection = apps.get_model("content", "RulesSection")
    RulesSection.objects.get_or_create(
        slug="sparring_rules",
        defaults={
            "title": "Правила спаррингов",
            "body": get_default_rules_body("sparring_rules"),
        },
    )


def remove_sparring_rules(apps, schema_editor):
    """Удалить раздел правил спаррингов при откате миграции."""
    RulesSection = apps.get_model("content", "RulesSection")
    RulesSection.objects.filter(slug="sparring_rules").delete()


class Migration(migrations.Migration):
    dependencies = [
        ("content", "0034_refresh_groups_playoff_rules"),
    ]

    operations = [
        migrations.RunPython(add_sparring_rules, remove_sparring_rules),
    ]
