"""Добавляет признак победного фото для галерей сайта и размечает существующие подписи."""

from __future__ import annotations

from typing import Any

from django.db import migrations, models

from apps.core.winner_photos import caption_indicates_winner


def backfill_winner_gallery_photos(apps: Any, schema_editor: Any) -> None:
    """Автоматически помечает уже загруженные фото галерей с победными подписями."""
    Photo = apps.get_model("content", "Photo")
    matching_ids: list[int] = [
        photo_id
        for photo_id, caption in Photo.objects.exclude(caption="").values_list(
            "id", "caption"
        )
        if caption_indicates_winner(caption)
    ]
    if matching_ids:
        Photo.objects.filter(id__in=matching_ids).update(is_winner_photo=True)


class Migration(migrations.Migration):

    dependencies = [
        ("content", "0035_add_sparring_rules"),
    ]

    operations = [
        migrations.AddField(
            model_name="photo",
            name="is_winner_photo",
            field=models.BooleanField(
                default=False,
                help_text="При просмотре такого фото в галерее звучит победная музыка.",
                verbose_name="На фото победители",
            ),
        ),
        migrations.RunPython(
            backfill_winner_gallery_photos,
            migrations.RunPython.noop,
        ),
    ]
