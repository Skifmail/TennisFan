"""Добавляет признак победного фото для галереи турнира и размечает существующие подписи."""

from __future__ import annotations

from typing import Any

from django.db import migrations, models

from apps.core.winner_photos import caption_indicates_winner


def backfill_winner_tournament_photos(apps: Any, schema_editor: Any) -> None:
    """Автоматически помечает уже загруженные фото турниров с победными подписями."""
    TournamentPhoto = apps.get_model("tournaments", "TournamentPhoto")
    matching_ids: list[int] = [
        photo_id
        for photo_id, caption in TournamentPhoto.objects.exclude(
            caption=""
        ).values_list("id", "caption")
        if caption_indicates_winner(caption)
    ]
    if matching_ids:
        TournamentPhoto.objects.filter(id__in=matching_ids).update(is_winner_photo=True)


class Migration(migrations.Migration):

    dependencies = [
        ("tournaments", "0087_tournament_postpayment_preopen_notified_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="tournamentphoto",
            name="is_winner_photo",
            field=models.BooleanField(
                default=False,
                help_text="При просмотре такого фото в галерее звучит победная музыка.",
                verbose_name="На фото победители",
            ),
        ),
        migrations.RunPython(
            backfill_winner_tournament_photos,
            migrations.RunPython.noop,
        ),
    ]
