"""
Courts models.
"""

import logging
from typing import cast

from django.conf import settings
from django.db import models

from apps.core.geo import GeoRegion
from apps.core.sports import VenueSport
from config.validators import CompressImageFieldsMixin, validate_image_max_2mb

from .surfaces import CourtSurface as CourtSurface
from .surfaces import (
    compose_surface_display,
    compose_venue_surface_display,
    normalize_padel_surface_codes,
    normalize_surface_codes,
)

logger = logging.getLogger(__name__)


class Court(CompressImageFieldsMixin, models.Model):
    """Tennis court / club model."""

    name = models.CharField("Название", max_length=200)
    venue_sport = models.CharField(
        "Вид спорта площадки",
        max_length=20,
        choices=VenueSport.choices,
        default=VenueSport.TENNIS,
        blank=True,
        db_index=True,
        help_text="Теннис, падел или оба. Падел-корт не смешивается с хардом и грунтом.",
    )
    has_glass_walls = models.BooleanField(
        "Стеклянные стены",
        default=False,
        help_text="Типично для падел-корта.",
    )
    padel_surfaces = models.JSONField(
        "Покрытие падел-корта",
        default=list,
        blank=True,
        help_text="Искусственная трава, Mondo или другое.",
    )
    slug = models.SlugField(
        "URL",
        unique=True,
        allow_unicode=True,
        help_text="Латиница или кириллица. Если пусто в админке — заполнится из названия.",
    )
    city = models.CharField("Населённый пункт", max_length=100)
    address = models.CharField("Адрес", max_length=255)
    district = models.CharField("Район", max_length=100, blank=True)
    region = models.CharField(
        "Регион",
        max_length=32,
        choices=GeoRegion.choices,
        blank=True,
        default="",
        db_index=True,
        help_text="Москва или область. Определяет набор доступных районов и городов.",
    )
    geo_area = models.ForeignKey(
        "core.GeoArea",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="courts",
        verbose_name="Район / город",
        help_text="Район Москвы или город области, из справочника. Поле «Район» — более точное место свободным текстом.",
    )
    description = models.TextField("Описание", blank=True)

    surface = models.CharField(
        "Покрытие",
        max_length=200,
        blank=True,
        default="",
        help_text="Собирается автоматически из выбранных покрытий.",
    )
    indoor_surfaces = models.JSONField(
        "Покрытие крытых кортов",
        default=list,
        blank=True,
        help_text="Хард, грунт, терафлекс или другое. Можно выбрать несколько.",
    )
    outdoor_surfaces = models.JSONField(
        "Покрытие открытых кортов",
        default=list,
        blank=True,
        help_text="Хард, грунт, терафлекс или другое. Можно выбрать несколько.",
    )
    courts_count = models.PositiveSmallIntegerField("Количество кортов", default=1)
    has_lighting = models.BooleanField("Освещение", default=True)
    is_indoor = models.BooleanField("Крытый", default=False)
    is_outdoor = models.BooleanField(
        "Открытый",
        default=False,
        help_text="У одного корта могут быть и крытые, и открытые поля.",
    )

    racket_rental = models.BooleanField("Прокат инвентаря", default=False)
    has_parking = models.BooleanField("Автомобильная парковка", default=False)
    racket_stringing = models.BooleanField("Перетяжка ракеток", default=False)
    has_training = models.BooleanField("Тренировки", default=False)

    phone = models.CharField("Телефон", max_length=50, blank=True)
    working_hours = models.CharField(
        "Время работы",
        max_length=255,
        blank=True,
        default="",
        help_text="Например: 7:00 до 23:00",
    )
    whatsapp = models.CharField("WhatsApp", max_length=20, blank=True)
    website = models.URLField("Сайт", blank=True)
    sells_balls = models.BooleanField("Теннисные мячи в продаже", default=False)
    sells_water = models.BooleanField("Вода в продаже", default=False)
    multiple_payment_methods = models.BooleanField(
        "Возможность оплаты разными способами", default=False
    )

    image = models.ImageField(
        "Фото", upload_to="courts/", blank=True, validators=[validate_image_max_2mb]
    )
    latitude = models.DecimalField(
        "Широта", max_digits=9, decimal_places=6, null=True, blank=True
    )
    longitude = models.DecimalField(
        "Долгота", max_digits=9, decimal_places=6, null=True, blank=True
    )

    price_per_hour = models.DecimalField(
        "Цена/час", max_digits=8, decimal_places=2, null=True, blank=True
    )
    rental_price_min = models.DecimalField(
        "Цена аренды от (₽/час)",
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
    )
    rental_price_max = models.DecimalField(
        "Цена аренды до (₽/час)",
        max_digits=8,
        decimal_places=2,
        null=True,
        blank=True,
    )
    is_active = models.BooleanField("Активен", default=True)

    created_at = models.DateTimeField("Создан", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлён", auto_now=True)

    class Meta:
        verbose_name = "Корт"
        verbose_name_plural = "Корты"
        ordering = ["name"]

    def __str__(self) -> str:
        return f"{self.name} ({self.city})"

    @property
    def display_address(self) -> str:
        """Адрес без повторённого населённого пункта."""
        from .geocoder import format_court_display_address

        return format_court_display_address(self.city, self.address)

    def save(self, *args, **kwargs) -> None:
        """Нормализовать выбранные покрытия и обновить строку для витрины."""
        self.sync_surface_display()
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            kwargs["update_fields"] = list(
                set(update_fields)
                | {"indoor_surfaces", "outdoor_surfaces", "padel_surfaces", "surface"}
            )
        super().save(*args, **kwargs)

    def sync_surface_display(self) -> None:
        """Записать канонические коды и человекочитаемую строку покрытия."""
        self.indoor_surfaces = normalize_surface_codes(self.indoor_surfaces)
        self.outdoor_surfaces = normalize_surface_codes(self.outdoor_surfaces)
        self.padel_surfaces = normalize_padel_surface_codes(self.padel_surfaces)
        if not self.venue_sport:
            self.venue_sport = VenueSport.TENNIS
        tennis_label = compose_surface_display(
            is_indoor=self.is_indoor,
            indoor_surfaces=self.indoor_surfaces,
            is_outdoor=self.is_outdoor,
            outdoor_surfaces=self.outdoor_surfaces,
        )
        self.surface = compose_venue_surface_display(
            tennis_label=tennis_label,
            venue_sport=self.venue_sport,
            padel_surfaces=self.padel_surfaces,
        )

    @property
    def whatsapp_url(self) -> str | None:
        if not self.whatsapp:
            return None
        phone = "".join(c for c in self.whatsapp if c.isdigit())
        if phone.startswith("8") and len(phone) == 11:
            phone = "7" + phone[1:]
        elif phone.startswith("7") and len(phone) == 11:
            pass
        elif len(phone) == 10:
            phone = "7" + phone
        else:
            return None
        return f"https://wa.me/{phone}"


class CourtPhoto(CompressImageFieldsMixin, models.Model):
    """Дополнительное фото корта для галереи (до 5 штук на корт)."""

    court = models.ForeignKey(
        Court,
        on_delete=models.CASCADE,
        related_name="photos",
        verbose_name="Корт",
    )
    image = models.ImageField(
        "Фото",
        upload_to="courts/gallery/",
        validators=[validate_image_max_2mb],
    )
    order = models.PositiveSmallIntegerField(
        "Порядок",
        default=0,
        help_text="Меньшее число — раньше в галерее.",
    )
    created_at = models.DateTimeField("Создано", auto_now_add=True)

    class Meta:
        verbose_name = "Фото корта"
        verbose_name_plural = "Фото кортов"
        ordering = ["order", "id"]

    def __str__(self) -> str:
        return f"Фото {self.court.name}"


class CourtApplicationStatus(models.TextChoices):
    """Статус заявки на добавление корта."""

    PENDING = "pending", "На рассмотрении"
    APPROVED = "approved", "Одобрена"
    REJECTED = "rejected", "Отклонена"


class CourtApplication(CompressImageFieldsMixin, models.Model):
    """Заявка владельца корта на добавление площадки на сайт. После одобрения создаётся Court."""

    class Meta:
        verbose_name = "Заявка на добавление корта"
        verbose_name_plural = "Заявки"
        ordering = ["-created_at"]

    status = models.CharField(
        "Статус",
        max_length=20,
        choices=CourtApplicationStatus.choices,
        default=CourtApplicationStatus.PENDING,
    )
    court = models.OneToOneField(
        Court,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="application",
        verbose_name="Созданный корт",
    )

    applicant_name = models.CharField("Контактное лицо", max_length=200)
    applicant_email = models.EmailField("Email заявителя")
    applicant_phone = models.CharField("Телефон заявителя", max_length=20, blank=True)

    name = models.CharField("Название", max_length=200)
    venue_sport = models.CharField(
        "Вид спорта площадки",
        max_length=20,
        choices=VenueSport.choices,
        default=VenueSport.TENNIS,
        blank=True,
    )
    has_glass_walls = models.BooleanField("Стеклянные стены", default=False)
    padel_surfaces = models.JSONField(
        "Покрытие падел-корта",
        default=list,
        blank=True,
    )
    city = models.CharField("Населённый пункт", max_length=100)
    address = models.CharField("Адрес", max_length=255)
    description = models.TextField("Описание", blank=True)

    surface = models.CharField(
        "Покрытие",
        max_length=200,
        blank=True,
        default="",
        help_text="Собирается автоматически из выбранных покрытий.",
    )
    indoor_surfaces = models.JSONField(
        "Покрытие крытых кортов",
        default=list,
        blank=True,
        help_text="Хард, грунт, терафлекс или другое. Можно выбрать несколько.",
    )
    outdoor_surfaces = models.JSONField(
        "Покрытие открытых кортов",
        default=list,
        blank=True,
        help_text="Хард, грунт, терафлекс или другое. Можно выбрать несколько.",
    )
    courts_count = models.PositiveSmallIntegerField("Количество кортов", default=1)
    has_lighting = models.BooleanField("Освещение", default=True)
    is_indoor = models.BooleanField("Крытый", default=False)
    is_outdoor = models.BooleanField(
        "Открытый",
        default=False,
        help_text="Можно выбрать одновременно с «Крытый», если есть оба формата.",
    )

    phone = models.CharField("Телефон", max_length=20, blank=True)
    whatsapp = models.CharField("WhatsApp", max_length=20, blank=True)
    website = models.URLField("Сайт", blank=True)

    image = models.ImageField(
        "Фото",
        upload_to="courts/applications/",
        blank=True,
        validators=[validate_image_max_2mb],
    )
    latitude = models.DecimalField(
        "Широта", max_digits=9, decimal_places=6, null=True, blank=True
    )
    longitude = models.DecimalField(
        "Долгота", max_digits=9, decimal_places=6, null=True, blank=True
    )
    price_per_hour = models.DecimalField(
        "Цена/час", max_digits=8, decimal_places=2, null=True, blank=True
    )

    created_at = models.DateTimeField("Создана", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлена", auto_now=True)

    def __str__(self) -> str:
        return f"{self.name} ({self.city}) — {self.get_status_display()}"

    def save(self, *args, **kwargs) -> None:
        """Нормализовать покрытия заявки перед сохранением."""
        self.sync_surface_display()
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            kwargs["update_fields"] = list(
                set(update_fields)
                | {"indoor_surfaces", "outdoor_surfaces", "padel_surfaces", "surface"}
            )
        super().save(*args, **kwargs)

    def sync_surface_display(self) -> None:
        """Записать канонические коды и человекочитаемую строку покрытия."""
        self.indoor_surfaces = normalize_surface_codes(self.indoor_surfaces)
        self.outdoor_surfaces = normalize_surface_codes(self.outdoor_surfaces)
        self.padel_surfaces = normalize_padel_surface_codes(self.padel_surfaces)
        if not self.venue_sport:
            self.venue_sport = VenueSport.TENNIS
        tennis_label = compose_surface_display(
            is_indoor=self.is_indoor,
            indoor_surfaces=self.indoor_surfaces,
            is_outdoor=self.is_outdoor,
            outdoor_surfaces=self.outdoor_surfaces,
        )
        self.surface = compose_venue_surface_display(
            tennis_label=tennis_label,
            venue_sport=self.venue_sport,
            padel_surfaces=self.padel_surfaces,
        )

    def approve_and_create_court(self) -> Court:
        """Создать Court из заявки, привязать к заявке, пометить одобренной."""
        if self.status != CourtApplicationStatus.PENDING:
            raise ValueError(
                "Можно одобрять только заявки со статусом «На рассмотрении»."
            )
        from apps.content.utils import generate_unique_slug

        slug = generate_unique_slug(
            model=Court,
            name=self.name,
            fallback="court",
            suffix_start=1,
        )
        court = Court.objects.create(
            name=self.name,
            slug=slug,
            city=self.city,
            address=self.address,
            description=self.description,
            venue_sport=self.venue_sport or VenueSport.TENNIS,
            has_glass_walls=self.has_glass_walls,
            padel_surfaces=self.padel_surfaces,
            indoor_surfaces=self.indoor_surfaces,
            outdoor_surfaces=self.outdoor_surfaces,
            courts_count=self.courts_count,
            has_lighting=self.has_lighting,
            is_indoor=self.is_indoor,
            is_outdoor=self.is_outdoor,
            phone=self.phone,
            whatsapp=self.whatsapp,
            website=self.website or "",
            latitude=self.latitude,
            longitude=self.longitude,
            price_per_hour=self.price_per_hour,
            is_active=True,
        )
        if self.image:
            court.image = self.image
            court.save(update_fields=["image"])
        self.court = court
        self.status = CourtApplicationStatus.APPROVED
        self.save(update_fields=["court", "status", "updated_at"])
        try:
            from apps.core.email_service import send_court_application_decision_email

            send_court_application_decision_email(self, approved=True)
        except Exception:
            logger.exception(
                "send_court_application_decision_email failed | application=%s",
                self.pk,
            )
        return cast(Court, court)


class CourtRating(models.Model):
    """Оценка корта от зарегистрированного пользователя (1–5 звёзд). Один пользователь — одна оценка на корт."""

    court = models.ForeignKey(
        Court,
        on_delete=models.CASCADE,
        related_name="ratings",
        verbose_name="Корт",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="court_ratings",
        verbose_name="Пользователь",
    )
    score = models.PositiveSmallIntegerField(
        "Оценка",
        choices=[(i, str(i)) for i in range(1, 6)],
    )
    created_at = models.DateTimeField("Создана", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлена", auto_now=True)

    class Meta:
        verbose_name = "Оценка корта"
        verbose_name_plural = "Оценки кортов"
        unique_together = (("court", "user"),)
        ordering = ["-updated_at"]

    def __str__(self) -> str:
        return f"{self.court.name}: {self.score} от {self.user}"


class CourtScheduleProvider(models.TextChoices):
    """Провайдер онлайн-расписания кортов."""

    FINDSPORT = "findsport", "FindSport"
    VIVACRM = "vivacrm", "VivaCRM"
    YCLIENTS = "yclients", "YCLIENTS"
    RESERVI = "reservi", "1С:Фитнес (Reservi)"
    LUNDAPADEL = "lundapadel", "LundaPadel"


class CourtScheduleSource(models.Model):
    """Источник онлайн-расписания (виджет бронирования) для площадки.

    У одного клуба может быть несколько источников — например, отдельно
    крытые и открытые корты, либо разные виды спорта.
    """

    court = models.ForeignKey(
        Court,
        on_delete=models.CASCADE,
        related_name="schedule_sources",
        verbose_name="Корт",
    )
    name = models.CharField(
        "Название источника",
        max_length=120,
        blank=True,
        default="",
        help_text="Например: «Крытый хард» или «Открытый грунт». Можно оставить пустым.",
    )
    provider = models.CharField(
        "Провайдер расписания",
        max_length=32,
        choices=CourtScheduleProvider.choices,
        db_index=True,
    )
    external_id = models.CharField(
        "Внешний ID",
        max_length=120,
        help_text=(
            "FindSport: ID площадки (напр. 5154); "
            "VivaCRM: tenantKey (напр. AsLVD1) или UUID виджета; "
            "YCLIENTS: ID формы (напр. 971026) или филиала; "
            "1С:Фитнес (Reservi): UUID api_key / salon_id; "
            "LundaPadel: UUID клуба (preferredClubs)."
        ),
    )
    booking_url = models.URLField(
        "Ссылка на бронирование",
        max_length=500,
        blank=True,
        default="",
        help_text="Прямая ссылка на виджет или страницу брони. Если пусто — берётся сайт корта.",
    )
    config = models.JSONField(
        "Параметры провайдера",
        default=dict,
        blank=True,
        help_text=(
            "Дополнительные параметры JSON: например master_service_id/widget_url "
            "для VivaCRM, company_id/staff_ids для YCLIENTS, "
            "club_id/room_ids/service_id для Reservi, "
            "sport_type для LundaPadel, exclude_keywords."
        ),
    )
    is_indoor = models.BooleanField(
        "Крытые корты",
        null=True,
        blank=True,
        help_text="Переопределяет тип корта (крытый/открытый) для слотов этого источника.",
    )
    surface_label = models.CharField(
        "Покрытие для слотов",
        max_length=80,
        blank=True,
        default="",
        help_text="Если пусто — используется покрытие из карточки корта.",
    )
    is_enabled = models.BooleanField("Включён", default=True, db_index=True)
    last_synced_at = models.DateTimeField(
        "Последняя синхронизация",
        null=True,
        blank=True,
        db_index=True,
    )
    last_slots_count = models.PositiveIntegerField(
        "Слотов при последней синхронизации",
        default=0,
    )
    last_error = models.TextField("Последняя ошибка", blank=True, default="")
    created_at = models.DateTimeField("Создан", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлён", auto_now=True)

    class Meta:
        verbose_name = "Источник расписания корта"
        verbose_name_plural = "Источники расписания кортов"
        ordering = ["court__name", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["court", "provider", "external_id"],
                name="unique_court_schedule_source",
            )
        ]

    def __str__(self) -> str:
        suffix = f" ({self.name})" if self.name else ""
        return f"{self.court.name}{suffix} — {self.get_provider_display()} [{self.external_id}]"

    @property
    def resolved_booking_url(self) -> str:
        """Вернуть итоговую ссылку для перехода к бронированию на сайте клуба."""
        if self.booking_url:
            return str(self.booking_url)
        if self.provider == CourtScheduleProvider.FINDSPORT and self.external_id:
            return f"https://findsport.ru/playground/{self.external_id}"
        if (
            self.provider == CourtScheduleProvider.YCLIENTS
            and self.external_id.isdigit()
            and not (isinstance(self.config, dict) and self.config.get("is_company_id"))
        ):
            return f"https://n{self.external_id}.yclients.com/"
        return str(self.court.website or "")


class CourtAvailabilitySlot(models.Model):
    """Кэшированный свободный слот корта, полученный из внешнего виджета."""

    court = models.ForeignKey(
        Court,
        on_delete=models.CASCADE,
        related_name="availability_slots",
        verbose_name="Корт",
    )
    source = models.ForeignKey(
        CourtScheduleSource,
        on_delete=models.CASCADE,
        related_name="slots",
        verbose_name="Источник расписания",
    )
    date = models.DateField("Дата", db_index=True)
    start_minute = models.PositiveSmallIntegerField(
        "Начало (минуты от 00:00)",
        db_index=True,
    )
    duration_minutes = models.PositiveSmallIntegerField(
        "Шаг слота (мин)",
        default=60,
    )
    max_duration_minutes = models.PositiveSmallIntegerField(
        "Доступно подряд (мин)",
        default=60,
    )
    court_label = models.CharField(
        "Корт / площадка",
        max_length=120,
        blank=True,
        default="",
    )
    surface = models.CharField("Покрытие", max_length=80, blank=True, default="")
    is_indoor = models.BooleanField("Крытый", null=True, blank=True)
    price = models.DecimalField(
        "Цена (₽/час)",
        max_digits=9,
        decimal_places=2,
        null=True,
        blank=True,
    )
    synced_at = models.DateTimeField("Обновлён", db_index=True)

    class Meta:
        verbose_name = "Свободный слот корта"
        verbose_name_plural = "Свободные слоты кортов"
        ordering = ["date", "start_minute", "court_label", "id"]
        indexes = [
            models.Index(
                fields=["court", "date", "start_minute"],
                name="court_slot_court_date_idx",
            ),
            models.Index(
                fields=["date", "start_minute"],
                name="court_slot_date_start_idx",
            ),
        ]

    def __str__(self) -> str:
        label = f" · {self.court_label}" if self.court_label else ""
        return (
            f"{self.court.name} {self.date.isoformat()} {self.start_time_label}{label}"
        )

    @property
    def start_time_label(self) -> str:
        """Время начала в формате ЧЧ:ММ."""
        hours, minutes = divmod(int(self.start_minute), 60)
        return f"{hours:02d}:{minutes:02d}"

    @property
    def end_time_label(self) -> str:
        """Время окончания базового слота в формате ЧЧ:ММ."""
        end_total = int(self.start_minute) + int(self.duration_minutes)
        hours, minutes = divmod(end_total, 60)
        return f"{hours:02d}:{minutes:02d}"
