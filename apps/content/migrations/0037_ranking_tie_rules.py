"""Обновить в правилах раздел о рейтинге: порядок мест при равном балле."""

from __future__ import annotations

import re
from typing import Any, Final

from django.db import migrations
from loguru import logger

from apps.content.rules_defaults import get_default_rules_body

# slug раздела правил → заголовок части, которую нужно заменить
SECTIONS: Final[tuple[tuple[str, str], ...]] = (
    ("rating_rules", "9. Рейтинг игроков"),
    ("rules_rating_algorithm", "10. Рейтинг игроков"),
)


def _part_pattern(heading: str) -> re.Pattern[str]:
    """Собрать шаблон части правил: от её заголовка до следующей части.

    Черта и заголовок любого уровня тоже считаются концом: под последней частью
    администратор мог дописать своё.
    """
    return re.compile(
        rf"<h3[^>]*>\s*{re.escape(heading)}\s*</h3>.*?(?=<h[1-6r]\b|\Z)", re.DOTALL
    )


def update_ranking_rules(apps: Any, schema_editor: Any) -> None:
    """Заменить только часть о рейтинге, сохранив правки остального текста.

    Текст правил редактируется в админке, поэтому переписывать раздел целиком
    нельзя. Пустой раздел не трогаем: сайт сам покажет шаблон.
    """
    RulesSection = apps.get_model("content", "RulesSection")
    for slug, heading in SECTIONS:
        section = RulesSection.objects.filter(slug=slug).first()
        if section is None or not section.body.strip():
            continue
        pattern = _part_pattern(heading)
        fresh = pattern.search(get_default_rules_body(slug))
        current = pattern.search(section.body)
        if fresh is None or current is None:
            logger.warning(
                "Правила «{}»: часть «{}» не найдена, обновите текст в админке",
                slug,
                heading,
            )
            continue
        section.body = (
            section.body[: current.start()]
            + fresh.group(0)
            + section.body[current.end() :]
        )
        section.save(update_fields=["body", "updated_at"])


def noop(apps: Any, schema_editor: Any) -> None:
    """Откат не возвращает прежний текст правил."""


class Migration(migrations.Migration):
    dependencies = [
        ("content", "0036_photo_is_winner_photo"),
    ]

    operations = [
        migrations.RunPython(update_ranking_rules, noop),
    ]
