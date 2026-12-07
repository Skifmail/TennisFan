"""Добавить дату связи с клиентом в заявку на тренировку."""

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.models import F


def backfill_contacted_at(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Проставить дату связи для уже обработанных заявок по времени обновления."""
    enrollment_model = apps.get_model("training", "TrainingEnrollment")
    alias = schema_editor.connection.alias
    enrollment_model.objects.using(alias).filter(
        status__in=["contacted", "confirmed", "completed"],
        contacted_at__isnull=True,
    ).update(contacted_at=F("updated_at"))


class Migration(migrations.Migration):
    dependencies = [
        ("training", "0026_preserve_existing_enrollment_assignments"),
    ]

    operations = [
        migrations.AddField(
            model_name="trainingenrollment",
            name="contacted_at",
            field=models.DateTimeField(
                blank=True,
                null=True,
                verbose_name="Дата связи",
            ),
        ),
        migrations.RunPython(backfill_contacted_at, migrations.RunPython.noop),
    ]
