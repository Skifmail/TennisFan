"""Обновление подписи источника «Сайт TennisFan» в карточке клиента CRM тренировок."""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("training", "0029_seed_training_crm_defaults"),
    ]

    operations = [
        migrations.AlterField(
            model_name="trainingcrmclient",
            name="source",
            field=models.CharField(
                choices=[
                    ("site", "Сайт TennisFan"),
                    ("telegram", "Telegram"),
                    ("whatsapp", "WhatsApp"),
                    ("max", "MAX"),
                    ("phone", "Звонок по телефону"),
                    ("avito", "Авито"),
                    ("profi", "Профи.ру"),
                    ("social", "Соцсети"),
                    ("referral", "Рекомендация / сарафан"),
                    ("court", "Лично на корте"),
                    ("other", "Другая площадка"),
                ],
                db_index=True,
                default="other",
                max_length=20,
                verbose_name="Источник",
            ),
        ),
    ]
