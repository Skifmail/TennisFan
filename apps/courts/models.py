"""
Courts models.
"""

import logging
from typing import cast

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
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
    GO2SPORT = "go2sport", "Go2Sport"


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
            "LundaPadel: UUID клуба (preferredClubs); "
            "Go2Sport: числовой ID клуба (data-id)."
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
            "sport_type для LundaPadel, stype для Go2Sport, exclude_keywords."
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


class CourtDiscoveryProvider(models.TextChoices):
    """Источник поиска организаций для автопоиска кортов."""

    TWOGIS = "2gis", "2ГИС (Places API)"
    YANDEX_SEARCH = "yandex_search", "Яндекс Поиск по организациям"


class CourtDiscoveryRunStatus(models.TextChoices):
    """Статус запуска автоматического поиска кортов."""

    PENDING = "pending", "В очереди"
    RUNNING = "running", "Выполняется"
    COMPLETED = "completed", "Завершён"
    FAILED = "failed", "Ошибка"


class CourtDiscoveryRun(models.Model):
    """Запуск автоматического поиска кортов и клубов по городу."""

    city = models.CharField("Город поиска", max_length=120, db_index=True)
    provider = models.CharField(
        "Источник поиска",
        max_length=32,
        choices=CourtDiscoveryProvider.choices,
        default=CourtDiscoveryProvider.TWOGIS,
        db_index=True,
    )
    venue_sport = models.CharField(
        "Вид спорта",
        max_length=20,
        choices=VenueSport.choices,
        default=VenueSport.TENNIS,
    )
    max_results = models.PositiveSmallIntegerField(
        "Лимит организаций",
        default=30,
        help_text=(
            "Сколько организаций максимум собрать за один запуск (от 5 до 100). "
            "При включённом пропуске существующих — сколько новых площадок набрать."
        ),
    )
    start_page = models.PositiveSmallIntegerField(
        "Стартовая страница",
        default=1,
        validators=[MinValueValidator(1), MaxValueValidator(50)],
        help_text=(
            "С какой страницы выдачи начать поиск (1 страница = 10 организаций). "
            "Например: 1 — с начала выдачи, 4 — с 31-й организации. "
            "На демо-ключе 2ГИС доступны страницы 1–5; на коммерческом ключе 2ГИС "
            "и в Яндекс Поиске — дальше."
        ),
    )
    skip_existing = models.BooleanField(
        "Пропускать уже существующие",
        default=False,
        help_text=(
            "Не добавлять в этот запуск корты, которые уже есть на сайте, и "
            "организации из прошлых запусков автопоиска. Поиск автоматически "
            "пролистает выдачу дальше, чтобы набрать до заданного лимита новых площадок."
        ),
    )
    use_llm = models.BooleanField(
        "Использовать GigaChat",
        default=True,
        help_text="Составлять описание и извлекать характеристики/цены/услуги с сайта через GigaChat.",
    )
    status = models.CharField(
        "Статус",
        max_length=20,
        choices=CourtDiscoveryRunStatus.choices,
        default=CourtDiscoveryRunStatus.PENDING,
        db_index=True,
    )
    total_found = models.PositiveIntegerField("Найдено в источнике", default=0)
    processed_count = models.PositiveIntegerField("Обработано", default=0)
    created_count = models.PositiveIntegerField("Создано кандидатов", default=0)
    duplicate_count = models.PositiveIntegerField("Совпадений с базой", default=0)
    skipped_existing_count = models.PositiveIntegerField(
        "Пропущено существующих",
        default=0,
        help_text=(
            "Сколько уже существующих на сайте кортов и прошлых кандидатов "
            "было пропущено на этапе поиска."
        ),
    )
    pages_fetched = models.PositiveSmallIntegerField(
        "Загружено страниц",
        default=0,
        help_text="Сколько запросов/страниц выдачи просмотрено в этом запуске.",
    )
    last_page = models.PositiveSmallIntegerField(
        "Последняя страница",
        default=0,
        help_text="Номер последней просмотренной логической страницы (1 стр. = 10 орг.).",
    )
    next_page = models.PositiveSmallIntegerField(
        "Следующая страница",
        null=True,
        blank=True,
        help_text="С какой страницы продолжить поиск в следующем запуске.",
    )
    has_more_pages = models.BooleanField(
        "Есть ещё страницы",
        default=False,
        help_text="В источнике остались непросмотренные организации — можно продолжить.",
    )
    pagination_note = models.CharField(
        "Примечание по выдаче",
        max_length=255,
        blank=True,
        default="",
        help_text="Пояснение о границах выдачи, числе страниц или лимите тарифа.",
    )
    error_message = models.TextField("Ошибка", blank=True, default="")
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="court_discovery_runs",
        verbose_name="Запустил",
    )
    created_at = models.DateTimeField("Запущен", auto_now_add=True)
    finished_at = models.DateTimeField("Завершён", null=True, blank=True)

    class Meta:
        verbose_name = "Автопоиск кортов"
        verbose_name_plural = "Автопоиск кортов"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return (
            f"Поиск «{self.city}» ({self.get_venue_sport_display()}) — "
            f"{self.get_status_display()}"
        )


class CourtDiscoveryCandidateStatus(models.TextChoices):
    """Статус кандидата на добавление корта."""

    READY = "ready", "Готов к добавлению"
    NEEDS_REVIEW = "needs_review", "Требует проверки"
    DUPLICATE = "duplicate", "Уже есть на сайте"
    IMPORTED = "imported", "Добавлен на сайт"
    REJECTED = "rejected", "Отклонён"


class CourtDiscoveryCandidate(models.Model):
    """Найденный автопоиском корт/клуб до публикации в основной каталог."""

    run = models.ForeignKey(
        CourtDiscoveryRun,
        on_delete=models.CASCADE,
        related_name="candidates",
        verbose_name="Запуск поиска",
    )
    status = models.CharField(
        "Статус",
        max_length=20,
        choices=CourtDiscoveryCandidateStatus.choices,
        default=CourtDiscoveryCandidateStatus.NEEDS_REVIEW,
        db_index=True,
    )
    external_source = models.CharField(
        "Источник",
        max_length=32,
        choices=CourtDiscoveryProvider.choices,
        default=CourtDiscoveryProvider.TWOGIS,
    )
    external_id = models.CharField(
        "Внешний ID", max_length=120, blank=True, default="", db_index=True
    )

    name = models.CharField("Название", max_length=200)
    venue_sport = models.CharField(
        "Вид спорта площадки",
        max_length=20,
        choices=VenueSport.choices,
        default=VenueSport.TENNIS,
        blank=True,
    )
    has_glass_walls = models.BooleanField("Стеклянные стены", default=False)
    padel_surfaces = models.JSONField("Покрытие падел-корта", default=list, blank=True)
    city = models.CharField("Населённый пункт", max_length=100)
    address = models.CharField("Адрес", max_length=255, blank=True, default="")
    district = models.CharField("Район", max_length=100, blank=True, default="")
    region = models.CharField(
        "Регион",
        max_length=32,
        choices=GeoRegion.choices,
        blank=True,
        default="",
    )
    geo_area = models.ForeignKey(
        "core.GeoArea",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="discovery_candidates",
        verbose_name="Район / город",
    )
    description = models.TextField("Описание", blank=True, default="")

    indoor_surfaces = models.JSONField(
        "Покрытие крытых кортов", default=list, blank=True
    )
    outdoor_surfaces = models.JSONField(
        "Покрытие открытых кортов", default=list, blank=True
    )
    courts_count = models.PositiveSmallIntegerField("Количество кортов", default=1)
    has_lighting = models.BooleanField("Освещение", default=True)
    is_indoor = models.BooleanField("Крытый", default=False)
    is_outdoor = models.BooleanField("Открытый", default=False)

    racket_rental = models.BooleanField("Прокат инвентаря", default=False)
    has_parking = models.BooleanField("Автомобильная парковка", default=False)
    racket_stringing = models.BooleanField("Перетяжка ракеток", default=False)
    has_training = models.BooleanField("Тренировки", default=False)
    sells_balls = models.BooleanField("Теннисные мячи в продаже", default=False)
    sells_water = models.BooleanField("Вода в продаже", default=False)
    multiple_payment_methods = models.BooleanField(
        "Возможность оплаты разными способами", default=False
    )

    phone = models.CharField("Телефон", max_length=50, blank=True, default="")
    working_hours = models.CharField(
        "Время работы", max_length=255, blank=True, default=""
    )
    whatsapp = models.CharField("WhatsApp", max_length=20, blank=True, default="")
    website = models.URLField("Сайт", max_length=500, blank=True, default="")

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

    photo_candidates = models.JSONField(
        "Найденные фото (URL)",
        default=list,
        blank=True,
        help_text="Список фото, найденных на сайте клуба (до 5 выбранных будут загружены при импорте).",
    )
    detected_schedule_sources = models.JSONField(
        "Найденные виджеты расписания",
        default=list,
        blank=True,
    )
    missing_fields = models.JSONField(
        "Незаполненные поля",
        default=list,
        blank=True,
    )
    review_notes = models.JSONField(
        "Что проверить вручную",
        default=list,
        blank=True,
    )
    llm_used = models.BooleanField("Обработано GigaChat", default=False)
    raw_source_data = models.JSONField(
        "Сырые данные источника",
        default=dict,
        blank=True,
    )

    duplicate_of = models.ForeignKey(
        Court,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="discovery_duplicates",
        verbose_name="Возможный дубль корта",
    )
    imported_court = models.ForeignKey(
        Court,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="discovery_imports",
        verbose_name="Добавленный корт",
    )
    created_at = models.DateTimeField("Найден", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлён", auto_now=True)

    class Meta:
        verbose_name = "Кандидат автопоиска"
        verbose_name_plural = "Кандидаты автопоиска"
        ordering = ["-created_at", "name"]
        indexes = [
            models.Index(
                fields=["run", "status"],
                name="court_disc_run_status_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.city}) — {self.get_status_display()}"

    def selected_photo_urls(self) -> list[str]:
        """Вернуть выбранные URL фотографий (главное фото идёт первым)."""
        items = [
            item
            for item in (self.photo_candidates or [])
            if isinstance(item, dict) and item.get("url") and item.get("selected", True)
        ]
        items.sort(key=lambda item: (0 if item.get("is_main") else 1))
        return [str(item["url"]) for item in items[:5]]

    def supported_schedule_sources(self) -> list[dict]:
        """Вернуть только поддерживаемые виджеты онлайн-расписания."""
        return [
            item
            for item in (self.detected_schedule_sources or [])
            if isinstance(item, dict) and item.get("supported")
        ]

    def compute_completeness(self) -> tuple[int, int, list[str], list[str]]:
        """Посчитать заполненность карточки, список пустых полей и замечаний.

        Returns:
            tuple[int, int, list[str], list[str]]:
                (заполнено, всего_проверок, missing_fields, notes).
        """
        checks: list[tuple[str, str, bool]] = [
            ("address", "Точный адрес", bool((self.address or "").strip())),
            (
                "coords",
                "Координаты",
                self.latitude is not None and self.longitude is not None,
            ),
            ("phone", "Телефон", bool((self.phone or "").strip())),
            ("website", "Сайт", bool((self.website or "").strip())),
            ("working_hours", "Время работы", bool((self.working_hours or "").strip())),
            ("description", "Описание", len((self.description or "").strip()) >= 30),
            (
                "indoor_outdoor",
                "Тип площадки (крытый/открытый)",
                bool(self.is_indoor or self.is_outdoor),
            ),
            (
                "surfaces",
                "Покрытие",
                bool(
                    self.indoor_surfaces or self.outdoor_surfaces or self.padel_surfaces
                ),
            ),
            (
                "price",
                "Цена аренды",
                any(
                    v is not None
                    for v in (
                        self.price_per_hour,
                        self.rental_price_min,
                        self.rental_price_max,
                    )
                ),
            ),
            ("photos", "Фотографии", bool(self.selected_photo_urls())),
        ]
        filled = sum(1 for _, _, ok in checks if ok)
        missing = [label for _, label, ok in checks if not ok]

        notes: list[str] = []
        if self.duplicate_of_id:
            notes.append("Найден похожий корт в базе — проверьте, не дубль ли это.")
        supported_sources = self.supported_schedule_sources()
        if len(supported_sources) > 1:
            notes.append(
                f"На сайте найдено {len(supported_sources)} виджетов расписания — "
                "возможен сетевой клуб с несколькими филиалами, проверьте источники после импорта."
            )
        if not self.selected_photo_urls():
            notes.append("Фото не найдены — добавьте вручную после импорта.")
        if not (self.is_indoor or self.is_outdoor):
            notes.append("Не удалось определить, крытый корт или открытый.")
        if not (self.indoor_surfaces or self.outdoor_surfaces or self.padel_surfaces):
            notes.append("Не удалось определить тип покрытия.")
        if all(
            v is None
            for v in (
                self.price_per_hour,
                self.rental_price_min,
                self.rental_price_max,
            )
        ):
            notes.append("Цена аренды не указана — проверьте вручную.")
        if not self.llm_used and (self.website or "").strip():
            notes.append(
                "GigaChat не применялся — проверьте описание и характеристики вручную."
            )

        return filled, len(checks), missing, notes

    def refresh_review_state(self, *, extra_notes: list[str] | None = None) -> None:
        """Обновить missing_fields, review_notes и статус (если не imported/rejected)."""
        self.indoor_surfaces = normalize_surface_codes(self.indoor_surfaces)
        self.outdoor_surfaces = normalize_surface_codes(self.outdoor_surfaces)
        self.padel_surfaces = normalize_padel_surface_codes(self.padel_surfaces)
        _, _, missing, notes = self.compute_completeness()
        if extra_notes:
            for note in extra_notes:
                cleaned = (note or "").strip()
                if cleaned and cleaned not in notes:
                    notes.append(cleaned)
        self.missing_fields = missing
        self.review_notes = notes

        if self.status in (
            CourtDiscoveryCandidateStatus.IMPORTED,
            CourtDiscoveryCandidateStatus.REJECTED,
        ):
            return
        if self.duplicate_of_id:
            self.status = CourtDiscoveryCandidateStatus.DUPLICATE
        elif (
            (self.address or "").strip()
            and self.latitude is not None
            and self.longitude is not None
            and (self.description or "").strip()
            and (self.is_indoor or self.is_outdoor)
            and bool(self.selected_photo_urls())
        ):
            self.status = CourtDiscoveryCandidateStatus.READY
        else:
            self.status = CourtDiscoveryCandidateStatus.NEEDS_REVIEW
