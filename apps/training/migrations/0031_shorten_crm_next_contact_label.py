"""Короткая подпись поля «Напомнить» в списке клиентов CRM тренировок."""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("training", "0030_alter_crm_client_source_site_label"),
    ]

    operations = [
        migrations.AlterField(
            model_name="trainingcrmclient",
            name="next_contact_date",
            field=models.DateField(
                blank=True,
                db_index=True,
                null=True,
                verbose_name="Напомнить",
            ),
        ),
    ]
