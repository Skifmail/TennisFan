"""Модели поведенческой аналитики: просмотры, присутствие, события и дневные срезы."""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils import timezone


class DeviceKind(models.TextChoices):
    """Тип устройства посетителя по User-Agent."""

    DESKTOP = "desktop", "Компьютер"
    MOBILE = "mobile", "Смартфон"
    TABLET = "tablet", "Планшет"
    UNKNOWN = "unknown", "Не определено"


class PageView(models.Model):
    """Один просмотр HTML-страницы посетителем.

    Строка создаётся только после согласия на cookie и только для людей:
    боты, статика, API и служебные маршруты не записываются.
    """

    created_at = models.DateTimeField("время", default=timezone.now, db_index=True)
    visitor_key = models.CharField("ключ посетителя", max_length=64, db_index=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="пользователь",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="analytics_pageviews",
    )
    is_staff = models.BooleanField("сотрудник", default=False)
    path = models.CharField("путь", max_length=512)
    view_name = models.CharField("маршрут", max_length=200, blank=True, default="")
    referer_host = models.CharField("источник", max_length=200, blank=True, default="")
    device = models.CharField(
        "устройство",
        max_length=16,
        choices=DeviceKind.choices,
        default=DeviceKind.UNKNOWN,
    )
    ip_hash = models.CharField("хэш IP", max_length=64, blank=True, default="")

    class Meta:
        verbose_name = "просмотр страницы"
        verbose_name_plural = "просмотры страниц"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["created_at", "path"], name="analytics_pv_date_path"),
            models.Index(
                fields=["visitor_key", "created_at"], name="analytics_pv_visitor_date"
            ),
            models.Index(fields=["user", "created_at"], name="analytics_pv_user_date"),
        ]

    def __str__(self) -> str:
        """Вернуть краткое описание просмотра для админки.

        Returns:
            str: Посетитель, путь и время просмотра.
        """
        return f"{self.visitor_key} {self.path} {self.created_at:%d.%m.%Y %H:%M}"


class Presence(models.Model):
    """Текущая сессия посетителя для экрана «кто сейчас онлайн».

    Одна запись на ключ посетителя. Обновляется при каждом просмотре страницы
    и heartbeat-запросом из браузера. Устаревшие записи удаляет cron.
    """

    visitor_key = models.CharField("ключ посетителя", max_length=64, unique=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="пользователь",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="analytics_presence",
    )
    is_staff = models.BooleanField("сотрудник", default=False)
    first_seen = models.DateTimeField("первое посещение", default=timezone.now)
    last_seen = models.DateTimeField("последняя активность", db_index=True)
    current_path = models.CharField("текущая страница", max_length=512, blank=True)
    current_title = models.CharField("заголовок страницы", max_length=200, blank=True)
    device = models.CharField(
        "устройство",
        max_length=16,
        choices=DeviceKind.choices,
        default=DeviceKind.UNKNOWN,
    )
    pageviews = models.PositiveIntegerField("просмотров за сессию", default=0)

    class Meta:
        verbose_name = "активная сессия"
        verbose_name_plural = "активные сессии"
        ordering = ["-last_seen"]

    def __str__(self) -> str:
        """Вернуть представление активной сессии.

        Returns:
            str: Ключ посетителя и последняя активность.
        """
        return f"{self.visitor_key} ({self.current_path})"

    @property
    def duration_seconds(self) -> int:
        """Вернуть длительность сессии от первого до последнего действия.

        Returns:
            int: Секунды на сайте (не меньше нуля).
        """
        return max(0, int((self.last_seen - self.first_seen).total_seconds()))

    @property
    def idle_seconds(self) -> int:
        """Вернуть время с последней активности посетителя.

        Returns:
            int: Секунды простоя (не меньше нуля).
        """
        return max(0, int((timezone.now() - self.last_seen).total_seconds()))


class AnalyticsEvent(models.Model):
    """Пользовательское событие (клик по элементу с data-analytics, действие JS).

    Принимается через ``sendBeacon``/GET-эндпоинт и используется для ответа
    на вопрос «куда кликают» без внедрения тяжёлых систем записи сессий.
    """

    created_at = models.DateTimeField("время", default=timezone.now, db_index=True)
    visitor_key = models.CharField("ключ посетителя", max_length=64, db_index=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="пользователь",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="analytics_events",
    )
    name = models.CharField("событие", max_length=64)
    path = models.CharField("страница", max_length=512, blank=True, default="")
    meta = models.JSONField("параметры", default=dict, blank=True)

    class Meta:
        verbose_name = "событие аналитики"
        verbose_name_plural = "события аналитики"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["name", "created_at"], name="analytics_ev_name_date"),
            models.Index(fields=["created_at", "path"], name="analytics_ev_date_path"),
        ]

    def __str__(self) -> str:
        """Вернуть краткое описание события.

        Returns:
            str: Имя события, страница и время.
        """
        return f"{self.name} {self.path} {self.created_at:%d.%m.%Y %H:%M}"


class DailyStat(models.Model):
    """Дневной агрегат посещаемости для быстрых отчётов за любой период.

    Наполняется командой ``analytics_rollup`` каждые 10 минут для сегодняшнего
    и вчерашнего дня. Экран аналитики читает только эту таблицу для графиков
    и карточек за период, не сканируя сырые просмотры.
    """

    date = models.DateField("дата", unique=True)
    pageviews = models.PositiveIntegerField("просмотров", default=0)
    visitors = models.PositiveIntegerField("уникальных посетителей", default=0)
    registered_visitors = models.PositiveIntegerField("авторизованных", default=0)
    guest_visitors = models.PositiveIntegerField("гостей", default=0)
    new_users = models.PositiveIntegerField("новых регистраций", default=0)
    events = models.PositiveIntegerField("событий", default=0)
    avg_duration_sec = models.PositiveIntegerField(
        "среднее время на сайте, с", default=0
    )

    class Meta:
        verbose_name = "дневной срез"
        verbose_name_plural = "дневные срезы"
        ordering = ["-date"]

    def __str__(self) -> str:
        """Вернуть дату среза.

        Returns:
            str: Дата в формате ДД.ММ.ГГГГ.
        """
        return f"{self.date:%d.%m.%Y}"
