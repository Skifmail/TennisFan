"""Модели поведенческой аналитики: просмотры, присутствие, события и дневные срезы."""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.db.models.functions import Now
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
    visitor_key = models.CharField("ключ посетителя", max_length=64)
    # Отдельный индекс не нужен: выборку по пользователю закрывает составной ниже.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="пользователь",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="analytics_pageviews",
        db_index=False,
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
    """Визит посетителя: действия без перерыва дольше 30 минут в одни сутки.

    Просмотр или heartbeat продлевает открытый визит одним ``UPDATE``. После
    паузы или полуночи создаётся новая строка. Изменяемые поля намеренно без
    индексов: PostgreSQL обновляет такую строку на месте (HOT). Таблица хранит
    только сегодня и вчера, поэтому остаётся маленькой; итоги закрытых дней
    ночью переносятся в ``DailyStat``.
    """

    visitor_key = models.CharField("ключ посетителя", max_length=64)
    # db_default нужен на время выкладки: прежняя версия не знает новых полей.
    day = models.DateField("сутки", default=timezone.localdate, db_default=Now())
    number = models.PositiveSmallIntegerField(
        "номер визита за сутки", default=1, db_default=1
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name="пользователь",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="analytics_presence",
    )
    is_staff = models.BooleanField("сотрудник", default=False)
    first_seen = models.DateTimeField("начало визита", default=timezone.now)
    last_seen = models.DateTimeField("последняя активность")
    current_path = models.CharField("текущая страница", max_length=512, blank=True)
    current_title = models.CharField("заголовок страницы", max_length=200, blank=True)
    device = models.CharField(
        "устройство",
        max_length=16,
        choices=DeviceKind.choices,
        default=DeviceKind.UNKNOWN,
    )
    pageviews = models.PositiveIntegerField("просмотров за визит", default=0)

    class Meta:
        verbose_name = "визит"
        verbose_name_plural = "визиты за двое суток"
        ordering = ["-last_seen"]
        constraints = [
            models.UniqueConstraint(
                fields=["visitor_key", "day", "number"], name="analytics_visit_unique"
            )
        ]

    def __str__(self) -> str:
        """Вернуть представление визита.

        Returns:
            str: Ключ посетителя и последняя активность.
        """
        return f"{self.visitor_key} ({self.current_path})"

    @property
    def duration_seconds(self) -> int:
        """Вернуть длительность визита от первого до последнего действия.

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
    visitor_key = models.CharField("ключ посетителя", max_length=64)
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

    def __str__(self) -> str:
        """Вернуть краткое описание события.

        Returns:
            str: Имя события, страница и время.
        """
        return f"{self.name} {self.path} {self.created_at:%d.%m.%Y %H:%M}"


class DailyStat(models.Model):
    """Обезличенный итог закрытых суток: только числа, хранится бессрочно.

    Записывается раз в сутки командой ``analytics_prune`` перед удалением сырых
    данных. Экран аналитики берёт отсюда прошлые дни, а сегодня и вчера считает
    по живым таблицам.
    """

    date = models.DateField("дата", unique=True)
    pageviews = models.PositiveIntegerField("просмотров", default=0)
    visitors = models.PositiveIntegerField("уникальных посетителей", default=0)
    registered_visitors = models.PositiveIntegerField("авторизованных", default=0)
    guest_visitors = models.PositiveIntegerField("гостей", default=0)
    new_users = models.PositiveIntegerField("новых регистраций", default=0)
    events = models.PositiveIntegerField("событий", default=0)
    visits = models.PositiveIntegerField("визитов", default=0, db_default=0)
    duration_total_sec = models.PositiveBigIntegerField(
        "общее время визитов, с", default=0, db_default=0
    )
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
