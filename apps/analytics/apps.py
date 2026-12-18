"""Конфигурация приложения аналитики."""

from django.apps import AppConfig


class AnalyticsConfig(AppConfig):
    """Подключает модели и админку поведенческой аналитики."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.analytics"
    verbose_name = "Аналитика сайта"
