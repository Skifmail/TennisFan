# Generated manually for 2GIS + Yandex dual-provider court discovery.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("courts", "0027_court_discovery_models"),
    ]

    operations = [
        migrations.AddField(
            model_name="courtdiscoveryrun",
            name="provider",
            field=models.CharField(
                choices=[
                    ("2gis", "2ГИС (Places API)"),
                    ("yandex_search", "Яндекс Поиск по организациям"),
                ],
                db_index=True,
                default="yandex_search",
                max_length=32,
                verbose_name="Источник поиска",
            ),
        ),
        migrations.AlterField(
            model_name="courtdiscoveryrun",
            name="provider",
            field=models.CharField(
                choices=[
                    ("2gis", "2ГИС (Places API)"),
                    ("yandex_search", "Яндекс Поиск по организациям"),
                ],
                db_index=True,
                default="2gis",
                max_length=32,
                verbose_name="Источник поиска",
            ),
        ),
        migrations.AlterField(
            model_name="courtdiscoverycandidate",
            name="external_source",
            field=models.CharField(
                choices=[
                    ("2gis", "2ГИС (Places API)"),
                    ("yandex_search", "Яндекс Поиск по организациям"),
                ],
                default="2gis",
                max_length=32,
                verbose_name="Источник",
            ),
        ),
    ]
