"""
Training models for adult tennis training.
"""

import logging
from decimal import Decimal
from typing import Any, cast

from django.db import models
from django.db.models.fields.files import ImageFieldFile
from django.utils import timezone

from apps.content.utils import SLUG_MAX_LENGTH
from apps.core.contact_utils import (
    build_max_url,
    build_telegram_url,
    build_whatsapp_url,
    format_russian_phone,
    get_max_display_contact,
    normalize_max_contact,
    normalize_russian_phone,
)
from apps.core.sports import VenueSport, venue_sport_labels
from apps.users.models import SkillLevel
from apps.users.skill_levels import SKILL_LEVEL_NTRP
from config.validators import CompressImageFieldsMixin, validate_image_max_2mb

logger = logging.getLogger(__name__)


class TrainingType(models.TextChoices):
    """Типы тренировок."""

    INDIVIDUAL = "individual", "Индивидуальная"
    GROUP = "group", "Групповая"
    MINI_GROUP = "mini_group", "Мини-группа (2-4 чел.)"
    SPARRING = "sparring", "Спарринг тренировка"
    SPLIT = "split", "Сплит"


class Coach(models.Model):
    """Tennis coach model. Может быть связан с User (тренером становится зарегистрированный пользователь)."""

    user = models.OneToOneField(
        "users.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="coach",
        verbose_name="Пользователь",
    )
    name = models.CharField("Имя", max_length=100)
    slug = models.SlugField("URL", unique=True)
    photo = models.ImageField(
        "Фото", upload_to="coaches/", blank=True, validators=[validate_image_max_2mb]
    )
    bio = models.TextField("Биография", blank=True)
    experience_years = models.PositiveSmallIntegerField("Опыт (лет)", default=0)
    specialization = models.CharField("Специализация", max_length=200, blank=True)

    phone = models.CharField("Телефон", max_length=20, blank=True)
    telegram = models.CharField("Telegram", max_length=100, blank=True)
    whatsapp = models.CharField("WhatsApp", max_length=20, blank=True)
    max_contact = models.CharField(
        "MAX",
        max_length=500,
        blank=True,
        help_text="Ссылка на профиль в мессенджере MAX или номер телефона, привязанный к MAX.",
    )

    city = models.CharField("Населённый пункт", max_length=100)
    sport = models.CharField(
        "Вид спорта",
        max_length=20,
        choices=VenueSport.choices,
        default=VenueSport.TENNIS,
        db_index=True,
    )
    is_active = models.BooleanField("Активен", default=True)

    created_at = models.DateTimeField("Создан", auto_now_add=True)

    class Meta:
        verbose_name = "Тренер"
        verbose_name_plural = "Тренеры"
        ordering = ["name"]

    def __str__(self) -> str:
        return str(self.name)

    @property
    def player_profile(self):
        """Связанный профиль игрока (если есть)."""
        from apps.users.models import Player  # локальный импорт, чтобы избежать циклов

        if not self.user_id:
            return None
        try:
            return self.user.player
        except (AttributeError, Player.DoesNotExist):
            return None

    @property
    def photo_or_avatar(self):
        """Фото тренера: собственное фото или аватар игрока, если фото не загружено."""
        if self.photo:
            return self.photo
        player = self.player_profile
        if player and player.avatar:
            return player.avatar
        return None

    @property
    def catalog_avatar(self) -> ImageFieldFile | None:
        """Аватар игрока для строки тренера; собственное фото — запасной вариант."""
        player = self.player_profile
        if player and player.avatar:
            return cast(ImageFieldFile, player.avatar)
        if self.photo:
            return cast(ImageFieldFile, self.photo)
        return None

    @property
    def is_highest_category(self) -> bool:
        """Показывать адресно выбранному тренеру рамку и подпись категории."""
        from .catalog_presentation import is_highest_category_coach

        return is_highest_category_coach(self.slug)

    @property
    def telegram_url(self) -> str | None:
        handle = self.telegram or (
            self.player_profile.telegram if self.player_profile else ""
        )
        return build_telegram_url(handle)

    @property
    def whatsapp_url(self) -> str | None:
        number = self.whatsapp or (
            self.player_profile.whatsapp if self.player_profile else ""
        )
        return build_whatsapp_url(number)

    @property
    def max_url(self) -> str | None:
        return build_max_url(self.max_contact or self.max_contact_display)

    @property
    def max_contact_display(self) -> str | None:
        """Нормализованное отображаемое значение контакта MAX."""
        raw = self.max_contact or (
            self.player_profile.max_contact if self.player_profile else ""
        )
        return get_max_display_contact(raw)

    @property
    def sports_display(self) -> list[str]:
        """Подписи видов спорта для публичной карточки тренера."""
        return venue_sport_labels(self.sport)


class CoachApplicationStatus(models.TextChoices):
    PENDING = "pending", "На рассмотрении"
    APPROVED = "approved", "Одобрена"
    REJECTED = "rejected", "Отклонена"


class CoachApplication(CompressImageFieldsMixin, models.Model):
    """Заявка «Стать тренером». После одобрения создаётся Coach."""

    class Meta:
        verbose_name = "Заявка на тренера"
        verbose_name_plural = "Заявки на тренера"
        ordering = ["-created_at"]

    status = models.CharField(
        "Статус",
        max_length=20,
        choices=CoachApplicationStatus.choices,
        default=CoachApplicationStatus.PENDING,
    )
    coach = models.OneToOneField(
        Coach,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="application",
        verbose_name="Созданный тренер",
    )
    applicant_user = models.ForeignKey(
        "users.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="coach_applications",
        verbose_name="Заявитель (пользователь)",
    )

    applicant_name = models.CharField("Контактное лицо", max_length=200)
    applicant_email = models.EmailField("Email заявителя")
    applicant_phone = models.CharField("Телефон заявителя", max_length=20, blank=True)

    name = models.CharField("Имя", max_length=100)
    photo = models.ImageField(
        "Фото",
        upload_to="coaches/applications/",
        blank=True,
        validators=[validate_image_max_2mb],
    )
    bio = models.TextField("Биография", blank=True)
    experience_years = models.PositiveSmallIntegerField("Опыт (лет)", default=0)
    specialization = models.CharField("Специализация", max_length=200, blank=True)

    phone = models.CharField("Телефон", max_length=20, blank=True)
    telegram = models.CharField("Telegram", max_length=100, blank=True)
    whatsapp = models.CharField("WhatsApp", max_length=20, blank=True)
    max_contact = models.CharField("MAX", max_length=500, blank=True)

    city = models.CharField("Населённый пункт", max_length=100)
    sport = models.CharField(
        "Вид спорта",
        max_length=20,
        choices=VenueSport.choices,
        default=VenueSport.TENNIS,
        db_index=True,
    )

    created_at = models.DateTimeField("Создана", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлена", auto_now=True)

    def __str__(self) -> str:
        return f"{self.name} ({self.city}) — {self.get_status_display()}"

    def approve_and_create_coach(self) -> Coach:
        """Одобрить заявку и создать профиль тренера.

        Args:
            None: Метод не принимает дополнительных аргументов.

        Returns:
            Coach: Созданный объект тренера.

        Raises:
            ValueError: Если заявка уже не в статусе ожидания.
        """
        if self.status != CoachApplicationStatus.PENDING:
            raise ValueError(
                "Можно одобрять только заявки со статусом «На рассмотрении»."
            )
        from apps.training.coach_defaults import unique_coach_slug

        slug = unique_coach_slug(self.name)
        coach = Coach.objects.create(
            user=self.applicant_user,
            name=self.name,
            slug=slug,
            bio=self.bio,
            experience_years=self.experience_years,
            specialization=self.specialization or "",
            phone=self.phone or "",
            telegram=self.telegram or "",
            whatsapp=self.whatsapp or "",
            max_contact=self.max_contact or "",
            city=self.city,
            sport=self.sport or VenueSport.TENNIS,
            is_active=True,
        )
        if self.photo:
            coach.photo = self.photo
            coach.save(update_fields=["photo"])
        self.coach = coach
        self.status = CoachApplicationStatus.APPROVED
        self.save(update_fields=["coach", "status", "updated_at"])
        try:
            from apps.training.billing_services import (
                grant_trial_subscription_if_configured,
            )

            grant_trial_subscription_if_configured(coach)
        except Exception:
            logger.exception(
                "grant_trial_subscription_if_configured failed | coach=%s",
                coach.pk,
            )
        try:
            from apps.core.email_service import send_coach_application_decision_email

            send_coach_application_decision_email(self, approved=True)
        except Exception:
            logger.exception(
                "send_coach_application_decision_email failed | application=%s",
                self.pk,
            )
        return cast(Coach, coach)


class Training(CompressImageFieldsMixin, models.Model):
    """Модель тренировки для взрослых."""

    pending_enrollments_count: int
    active_enrollments_count: int

    title = models.CharField("Название", max_length=200)
    slug = models.SlugField("URL", unique=True)
    sport = models.CharField(
        "Вид спорта",
        max_length=20,
        choices=VenueSport.choices,
        default=VenueSport.TENNIS,
        db_index=True,
    )
    description = models.TextField("Описание")
    short_description = models.CharField("Краткое описание", max_length=300, blank=True)

    type_prices = models.JSONField(
        "Типы и цены",
        default=dict,
        blank=True,
        help_text="Словарь {тип_тренировки: цена}. Пример: {'individual': 3000, 'group': 1500}.",
    )
    skill_levels = models.JSONField(
        "Уровни",
        default=list,
        blank=True,
        help_text="Список выбранных уровней (novice, amateur, experienced, advanced, professional).",
    )
    target_levels = models.JSONField(
        "Целевые уровни силы",
        default=list,
        blank=True,
        help_text="Список целевых уровней силы.",
    )

    coach = models.ForeignKey(
        Coach,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="trainings",
        verbose_name="Тренер",
    )
    courts = models.ManyToManyField(
        "courts.Court",
        blank=True,
        related_name="trainings",
        verbose_name="Корты",
        help_text="Один тренер может проводить тренировки на разных площадках.",
    )
    city = models.CharField("Населённый пункт", max_length=100)

    duration_minutes = models.PositiveSmallIntegerField(
        "Длительность (мин)", default=60
    )
    max_participants = models.PositiveSmallIntegerField("Макс. участников", default=1)

    price_min = models.DecimalField(
        "Цена от", max_digits=10, decimal_places=2, null=True, blank=True
    )
    price_max = models.DecimalField(
        "Цена до", max_digits=10, decimal_places=2, null=True, blank=True
    )

    court_price_min = models.DecimalField(
        "Цена за корт от", max_digits=10, decimal_places=2, null=True, blank=True
    )
    court_price_max = models.DecimalField(
        "Цена за корт до", max_digits=10, decimal_places=2, null=True, blank=True
    )
    court_has_extra_fee = models.BooleanField(
        "Корт оплачивается отдельно",
        default=False,
        help_text=(
            "Отметьте, если аренда корта оплачивается отдельно, но точная стоимость "
            "не указана. На странице тренировки будет показано «+ корт»."
        ),
    )

    schedule = models.TextField(
        "Расписание", blank=True, help_text="Дни и время проведения"
    )
    image = models.ImageField(
        "Изображение",
        upload_to="trainings/",
        blank=True,
        validators=[validate_image_max_2mb],
    )

    is_active = models.BooleanField("Активно", default=True)

    created_at = models.DateTimeField("Создано", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)

    class Meta:
        verbose_name = "Тренировка"
        verbose_name_plural = "Тренировки"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return str(self.title)

    def save(self, *args, **kwargs) -> None:
        """Сгенерировать или обрезать slug, чтобы он помещался в varchar(50)."""
        if not self.slug or len(self.slug) > SLUG_MAX_LENGTH:
            from apps.content.utils import generate_unique_slug

            self.slug = generate_unique_slug(
                model=type(self),
                name=self.title,
                slug=self.slug,
                instance=self,
                fallback="training",
            )
        super().save(*args, **kwargs)

    @property
    def training_types(self) -> list[str]:
        """Список выбранных типов тренировки (ключи из type_prices)."""
        return list((self.type_prices or {}).keys())

    @property
    def training_types_display(self) -> list[str]:
        """Человекочитаемые названия выбранных типов тренировки."""
        mapping = dict(TrainingType.choices)
        return [mapping.get(t, t) for t in self.training_types]

    @property
    def sports_display(self) -> list[str]:
        """Подписи видов спорта для карточки тренировки."""
        return venue_sport_labels(self.sport)

    @property
    def type_prices_display(self) -> list[tuple[str, str]]:
        """Список (название типа, цена) для отображения."""
        mapping = dict(TrainingType.choices)
        result: list[tuple[str, str]] = []
        for t, price in (self.type_prices or {}).items():
            label = mapping.get(t, t)
            result.append((label, f"{price:,.0f} ₽" if price else "—"))
        return result

    @property
    def skill_levels_display(self) -> list[str]:
        """Человекочитаемые названия выбранных уровней с числовым диапазоном."""
        mapping = dict(SkillLevel.choices)
        result: list[str] = []
        for lvl in self.skill_levels or []:
            label = mapping.get(lvl, lvl)
            ntrp = SKILL_LEVEL_NTRP.get(lvl, "")
            result.append(f"{label} ({ntrp})" if ntrp else label)
        return result

    @property
    def target_levels_display(self) -> list[str]:
        """Человекочитаемые названия выбранных целевых уровней с числовым диапазоном."""
        mapping = dict(SkillLevel.choices)
        result: list[str] = []
        for lvl in self.target_levels or []:
            label = mapping.get(lvl, lvl)
            ntrp = SKILL_LEVEL_NTRP.get(lvl, "")
            result.append(f"{label} ({ntrp})" if ntrp else label)
        return result

    @property
    def price_display(self) -> str:
        """Строковое представление диапазона цены."""
        if self.price_min and self.price_max:
            if self.price_min == self.price_max:
                return f"{self.price_min:,.0f} ₽"
            return f"{self.price_min:,.0f} – {self.price_max:,.0f} ₽"
        if self.price_min:
            return f"от {self.price_min:,.0f} ₽"
        if self.price_max:
            return f"до {self.price_max:,.0f} ₽"
        return ""

    @property
    def court_price_display(self) -> str:
        """Строковое представление диапазона цены за корт."""
        if (
            self.court_has_extra_fee
            and not self.court_price_min
            and not self.court_price_max
        ):
            return "+ корт"
        if self.court_price_min and self.court_price_max:
            if self.court_price_min == self.court_price_max:
                return f"+ корт {self.court_price_min:,.0f} ₽"
            return f"+ корт {self.court_price_min:,.0f} – {self.court_price_max:,.0f} ₽"
        if self.court_price_min:
            return f"+ корт от {self.court_price_min:,.0f} ₽"
        if self.court_price_max:
            return f"+ корт до {self.court_price_max:,.0f} ₽"
        return ""


class TrainingEnrollment(models.Model):
    """Заявка игрока с исходным тренером и отдельным назначением администратора."""

    training_id: int
    requested_coach_id: int | None
    assigned_coach_id: int | None
    assigned_by_id: int | None
    player_id: int | None
    desired_court_id: int | None
    crm_client_id: int | None

    class Status(models.TextChoices):
        PENDING = "pending", "Ожидает"
        CONTACTED = "contacted", "Связались"
        CONFIRMED = "confirmed", "Подтверждено"
        CANCELLED = "cancelled", "Отменено"
        COMPLETED = "completed", "Завершено"

    training = models.ForeignKey(
        Training,
        on_delete=models.CASCADE,
        related_name="enrollments",
        verbose_name="Тренировка",
    )
    requested_coach = models.ForeignKey(
        Coach,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="requested_enrollments",
        verbose_name="Исходный тренер",
    )
    requested_coach_name = models.CharField(
        "Имя исходного тренера при записи", max_length=100, blank=True
    )
    assigned_coach = models.ForeignKey(
        Coach,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_enrollments",
        verbose_name="Назначенный тренер",
    )
    assigned_by = models.ForeignKey(
        "users.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="distributed_training_enrollments",
        verbose_name="Распределил",
    )
    assigned_at = models.DateTimeField("Дата распределения", null=True, blank=True)
    player = models.ForeignKey(
        "users.Player",
        on_delete=models.CASCADE,
        related_name="training_enrollments",
        verbose_name="Игрок",
        null=True,
        blank=True,
    )
    status = models.CharField(
        "Статус", max_length=20, choices=Status.choices, default=Status.PENDING
    )
    full_name = models.CharField("ФИО", max_length=200, blank=True)
    telegram = models.CharField("Telegram", max_length=100, blank=True)
    whatsapp = models.CharField("WhatsApp", max_length=20, blank=True)
    email = models.EmailField("Email", blank=True)
    preferred_datetime = models.DateTimeField(
        "Предпочтительное время", null=True, blank=True
    )
    desired_court = models.ForeignKey(
        "courts.Court",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="enrollment_requests",
        verbose_name="Желаемый корт",
    )
    message = models.TextField("Сообщение", blank=True)
    admin_note = models.TextField(
        "Заметка CRM",
        blank=True,
        help_text="Внутренняя заметка администратора или тренера по заявке.",
    )
    crm_client = models.ForeignKey(
        "TrainingCRMClient",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="enrollments",
        verbose_name="Клиент в CRM",
    )
    contacted_at = models.DateTimeField("Дата связи", null=True, blank=True)

    created_at = models.DateTimeField("Создано", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)

    class Meta:
        verbose_name = "Запись на тренировку"
        verbose_name_plural = "Записи на тренировки"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.get_display_name()} на {self.training}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Сохранить заявку, зафиксировав исходного тренера и дату связи с клиентом."""
        if self._state.adding and self.training_id:
            coach = self.training.coach
            self.requested_coach = coach
            self.requested_coach_name = coach.name if coach is not None else ""

        contacted_statuses = {
            self.Status.CONTACTED,
            self.Status.CONFIRMED,
            self.Status.COMPLETED,
        }
        contacted_changed = False
        if self.status in contacted_statuses and self.contacted_at is None:
            self.contacted_at = timezone.now()
            contacted_changed = True
        elif self.status == self.Status.PENDING and self.contacted_at is not None:
            self.contacted_at = None
            contacted_changed = True

        update_fields = kwargs.get("update_fields")
        if contacted_changed and update_fields is not None:
            kwargs["update_fields"] = list({*update_fields, "contacted_at"})

        super().save(*args, **kwargs)

    def get_display_name(self) -> str:
        """Имя для карточки заявки.

        Returns:
            str: ФИО заявки, иначе имя или email игрока, иначе «Анонимный игрок».
        """
        full_name = (self.full_name or "").strip()
        if full_name:
            return full_name
        player = self.player
        if player is not None:
            user = getattr(player, "user", None)
            if user is not None:
                name = (user.get_display_name() or "").strip()
                if name:
                    return name
        return "Анонимный игрок"

    @property
    def telegram_url(self) -> str | None:
        """Прямая ссылка на чат с клиентом в Telegram."""
        if not self.telegram:
            return None
        u = self.telegram.strip().lstrip("@")
        return str(f"https://t.me/{u}") if u else None

    @property
    def whatsapp_url(self) -> str | None:
        """Прямая ссылка на чат с клиентом в WhatsApp."""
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

    @property
    def phone_url(self) -> str | None:
        """Ссылка tel: для быстрого звонка клиенту с телефона."""
        normalized = normalize_russian_phone(self.whatsapp)
        return f"tel:{normalized}" if normalized else None

    @property
    def telegram_handle_display(self) -> str:
        """Отображаемый ник в Telegram с символом @."""
        raw = (self.telegram or "").strip()
        if not raw:
            return ""
        if raw.startswith(("http://", "https://", "@")):
            return raw
        return f"@{raw}"

    @property
    def contact_summary_items(self) -> list[tuple[str, str]]:
        """Список заполненных контактов клиента для быстрого просмотра тренером."""
        items: list[tuple[str, str]] = []
        tg = self.telegram_handle_display
        if tg:
            items.append(("Telegram", tg))
        wa = (self.whatsapp or "").strip()
        if wa:
            items.append(("Телефон", wa))
        mail = (self.email or "").strip()
        if mail:
            items.append(("Email", mail))
        return items

    @property
    def player_summary_badges(self) -> list[str]:
        """Краткие игровые характеристики зарегистрированного клиента для тренера."""
        player = self.player
        if player is None:
            return []
        badges: list[str] = []
        skill_label = player.get_skill_level_display()
        if player.ntrp_level:
            badges.append(f"{skill_label} · NTRP {float(player.ntrp_level):g}")
        elif skill_label:
            badges.append(str(skill_label))
        if player.forehand:
            badges.append(str(player.get_forehand_display()))
        if player.matches_played > 0:
            badges.append(f"Матчей: {player.matches_played}")
        if player.city:
            badges.append(player.city)
        return badges

    @property
    def status_filter_group(self) -> str:
        """Группа фильтрации карточки в кабинете тренера."""
        if self.status == self.Status.PENDING:
            return "pending"
        if self.status in {self.Status.CONTACTED, self.Status.CONFIRMED}:
            return "active"
        return "archive"


class TrainingCRMClientSource(models.TextChoices):
    """Источники привлечения клиентов на тренировки."""

    SITE = "site", "Сайт TennisFan"
    TELEGRAM = "telegram", "Telegram"
    WHATSAPP = "whatsapp", "WhatsApp"
    MAX = "max", "MAX"
    PHONE = "phone", "Звонок по телефону"
    AVITO = "avito", "Авито"
    PROFI = "profi", "Профи.ру"
    SOCIAL = "social", "Соцсети"
    REFERRAL = "referral", "Рекомендация / сарафан"
    COURT = "court", "Лично на корте"
    OTHER = "other", "Другая площадка"


class TrainingCRMClientStatus(models.TextChoices):
    """Рабочие статусы клиента в CRM тренировок."""

    LEAD = "lead", "Новый контакт"
    TRIAL = "trial", "Пробная тренировка"
    ACTIVE = "active", "Постоянный клиент"
    PAUSED = "paused", "На паузе"
    INACTIVE = "inactive", "Архив / Не занимается"


class TrainingCRMClient(models.Model):
    """Единая карточка клиента тренировок (с сайта и со сторонних площадок)."""

    player_id: int | None
    assigned_coach_id: int | None
    preferred_court_id: int | None
    created_by_id: int | None

    full_name = models.CharField("ФИО / имя клиента", max_length=200)
    player = models.ForeignKey(
        "users.Player",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="training_crm_profiles",
        verbose_name="Игрок на сайте",
        help_text="Привяжите профиль игрока, если клиент зарегистрирован на платформе.",
    )
    assigned_coach = models.ForeignKey(
        Coach,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="crm_clients",
        verbose_name="Закреплённый тренер",
    )
    sport = models.CharField(
        "Вид спорта",
        max_length=20,
        choices=VenueSport.choices,
        default=VenueSport.TENNIS,
        db_index=True,
    )
    skill_level = models.CharField(
        "Уровень игры",
        max_length=20,
        choices=SkillLevel.choices,
        blank=True,
    )

    phone = models.CharField("Телефон", max_length=30, blank=True)
    whatsapp = models.CharField("WhatsApp", max_length=30, blank=True)
    telegram = models.CharField("Telegram", max_length=100, blank=True)
    max_contact = models.CharField("MAX", max_length=500, blank=True)
    email = models.EmailField("Email", blank=True)

    city = models.CharField("Населённый пункт", max_length=100, blank=True)
    preferred_court = models.ForeignKey(
        "courts.Court",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="training_crm_clients",
        verbose_name="Удобный корт",
    )
    preferred_location_note = models.CharField(
        "Удобные корты / район / время",
        max_length=250,
        blank=True,
        help_text="Например: ЮЗАО, будни после 19:00 или свой корт.",
    )

    source = models.CharField(
        "Источник",
        max_length=20,
        choices=TrainingCRMClientSource.choices,
        default=TrainingCRMClientSource.OTHER,
        db_index=True,
    )
    source_details = models.CharField(
        "Детали источника",
        max_length=200,
        blank=True,
        help_text="Например: объявление спарринг Москва, рекомендация от Ивана.",
    )
    status = models.CharField(
        "Статус клиента",
        max_length=20,
        choices=TrainingCRMClientStatus.choices,
        default=TrainingCRMClientStatus.LEAD,
        db_index=True,
    )
    next_contact_date = models.DateField(
        "Напомнить",
        null=True,
        blank=True,
        db_index=True,
    )
    last_contacted_at = models.DateTimeField(
        "Последний контакт",
        null=True,
        blank=True,
    )
    notes = models.TextField(
        "Заметки тренера",
        blank=True,
        help_text="Цели, техника, травмы, пожелания по спаррингам и расписанию.",
    )
    created_by = models.ForeignKey(
        "users.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_training_crm_clients",
        verbose_name="Кто внёс",
    )
    created_at = models.DateTimeField("Создан", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлён", auto_now=True)

    class Meta:
        verbose_name = "Клиент тренировок"
        verbose_name_plural = "База клиентов"
        ordering = ["-updated_at", "-created_at"]

    def __str__(self) -> str:
        return f"{self.full_name} ({self.get_source_display()})"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Нормализовать российские телефоны и контакты перед сохранением."""
        if self.phone:
            norm_phone = normalize_russian_phone(self.phone)
            self.phone = norm_phone if norm_phone else self.phone.strip()
        if self.whatsapp:
            norm_wa = normalize_russian_phone(self.whatsapp)
            self.whatsapp = norm_wa if norm_wa else self.whatsapp.strip()
        if self.max_contact:
            self.max_contact = normalize_max_contact(self.max_contact)
        super().save(*args, **kwargs)

    @property
    def effective_phone(self) -> str:
        """Вернуть основной номер телефона клиента из карточки или профиля игрока."""
        raw = (self.phone or self.whatsapp or "").strip()
        if raw:
            return raw
        if self.player_id and self.player and getattr(self.player, "user", None):
            return str(self.player.user.phone or "").strip()
        return ""

    @property
    def phone_url(self) -> str | None:
        """Ссылка tel: для звонка в один клик."""
        normalized = normalize_russian_phone(self.effective_phone)
        return f"tel:{normalized}" if normalized else None

    @property
    def phone_display(self) -> str:
        """Телефон для показа: читаемый формат, а при ошибке — как введён."""
        raw = self.effective_phone
        if not raw:
            return ""
        return format_russian_phone(raw) or raw

    @property
    def phone_is_valid(self) -> bool:
        """Похож ли сохранённый телефон на российский номер."""
        return (
            bool(self.effective_phone)
            and normalize_russian_phone(self.effective_phone) is not None
        )

    @property
    def whatsapp_url(self) -> str | None:
        """Ссылка на чат WhatsApp клиента."""
        raw = (self.whatsapp or self.phone or "").strip()
        if not raw and self.player_id and self.player:
            raw = (self.player.whatsapp or "").strip()
        return build_whatsapp_url(raw)

    @property
    def telegram_url(self) -> str | None:
        """Ссылка на чат Telegram клиента."""
        raw = (self.telegram or "").strip()
        if not raw and self.player_id and self.player:
            raw = (self.player.telegram or "").strip()
        return build_telegram_url(raw)

    @property
    def max_url(self) -> str | None:
        """Ссылка на профиль клиента в мессенджере MAX."""
        raw = (self.max_contact or "").strip()
        if not raw and self.player_id and self.player:
            raw = (self.player.max_contact or "").strip()
        return build_max_url(raw)

    @property
    def effective_email(self) -> str:
        """Вернуть email из карточки или связанного аккаунта игрока."""
        if self.email:
            return str(self.email).strip()
        if self.player_id and self.player and getattr(self.player, "user", None):
            return str(self.player.user.email or "").strip()
        return ""

    @property
    def effective_skill_display(self) -> str:
        """Человекочитаемый уровень игры с NTRP из карточки или профиля игрока."""
        level = self.skill_level
        if not level and self.player_id and self.player:
            level = self.player.skill_level or ""
        if not level:
            return ""
        label = dict(SkillLevel.choices).get(level, level)
        ntrp = SKILL_LEVEL_NTRP.get(level, "")
        return f"{label} ({ntrp})" if ntrp else str(label)


class TrainingCRMSessionStatus(models.TextChoices):
    """Статусы проведения тренировки с клиентом."""

    SCHEDULED = "scheduled", "Запланирована"
    CONFIRMED = "confirmed", "Подтверждена"
    COMPLETED = "completed", "Проведена"
    CANCELLED_CLIENT = "cancelled_client", "Отмена клиентом"
    CANCELLED_COACH = "cancelled_coach", "Отмена тренером"
    NO_SHOW = "no_show", "Не пришёл"


class TrainingCRMPaymentStatus(models.TextChoices):
    """Статусы оплаты тренировки."""

    UNPAID = "unpaid", "Не оплачено"
    PAID = "paid", "Оплачено"
    PACKAGE = "package", "По абонементу"
    FREE = "free", "Бесплатно / пробная"


class TrainingCRMSession(models.Model):
    """Конкретное занятие клиента с тренером (расписание, посещаемость и оплата)."""

    client_id: int
    coach_id: int | None
    training_id: int | None
    enrollment_id: int | None
    court_id: int | None
    created_by_id: int | None

    client = models.ForeignKey(
        TrainingCRMClient,
        on_delete=models.CASCADE,
        related_name="sessions",
        verbose_name="Клиент",
    )
    coach = models.ForeignKey(
        Coach,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="crm_sessions",
        verbose_name="Тренер",
    )
    training = models.ForeignKey(
        Training,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="crm_sessions",
        verbose_name="Программа на сайте",
    )
    enrollment = models.ForeignKey(
        TrainingEnrollment,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="crm_sessions",
        verbose_name="Исходная заявка с сайта",
    )
    sport = models.CharField(
        "Вид спорта",
        max_length=20,
        choices=VenueSport.choices,
        default=VenueSport.TENNIS,
    )
    training_type = models.CharField(
        "Формат занятия",
        max_length=20,
        choices=TrainingType.choices,
        default=TrainingType.INDIVIDUAL,
    )
    scheduled_at = models.DateTimeField("Дата и время", db_index=True)
    duration_minutes = models.PositiveSmallIntegerField(
        "Длительность (мин)", default=60
    )
    court = models.ForeignKey(
        "courts.Court",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="training_crm_sessions",
        verbose_name="Корт (из базы)",
    )
    location_text = models.CharField(
        "Площадка / корт (текстом)",
        max_length=200,
        blank=True,
        help_text="Заполните, если тренировка проходит на корте вне каталога сайта.",
    )
    status = models.CharField(
        "Статус занятия",
        max_length=20,
        choices=TrainingCRMSessionStatus.choices,
        default=TrainingCRMSessionStatus.SCHEDULED,
        db_index=True,
    )
    price = models.DecimalField(
        "Стоимость тренеру (₽)",
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    court_price = models.DecimalField(
        "Стоимость корта (₽)",
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    payment_status = models.CharField(
        "Статус оплаты",
        max_length=20,
        choices=TrainingCRMPaymentStatus.choices,
        default=TrainingCRMPaymentStatus.UNPAID,
        db_index=True,
    )
    notes = models.TextField(
        "Заметка по занятию",
        blank=True,
        help_text="План тренировки, прогресс игрока, договорённости.",
    )
    created_by = models.ForeignKey(
        "users.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_training_crm_sessions",
        verbose_name="Кто создал",
    )
    created_at = models.DateTimeField("Создано", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)

    class Meta:
        verbose_name = "Занятие с клиентом"
        verbose_name_plural = "Журнал занятий"
        ordering = ["-scheduled_at"]

    def __str__(self) -> str:
        local_dt = (
            timezone.localtime(self.scheduled_at)
            if timezone.is_aware(self.scheduled_at)
            else self.scheduled_at
        )
        return f"{self.client.full_name} — {local_dt:%d.%m.%Y %H:%M}"

    @property
    def location_display(self) -> str:
        """Отображаемое место проведения занятия."""
        if self.court_id and self.court:
            return str(self.court.name)
        if self.location_text:
            return str(self.location_text)
        return "Площадка не указана"


class TrainingCRMContactActionType(models.TextChoices):
    """Типы касаний и событий в истории клиента тренировок."""

    CALL = "call", "Звонок"
    MESSAGE = "message", "Сообщение в мессенджере"
    NOTE = "note", "Заметка"
    STATUS_CHANGE = "status_change", "Смена статуса"
    SESSION_BOOKED = "session_booked", "Запись на занятие"


class TrainingCRMContactLog(models.Model):
    """Хронология контактов, звонков и заметок по клиенту тренировок."""

    client_id: int
    actor_id: int | None

    client = models.ForeignKey(
        TrainingCRMClient,
        on_delete=models.CASCADE,
        related_name="contact_logs",
        verbose_name="Клиент",
    )
    actor = models.ForeignKey(
        "users.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="training_crm_contact_logs",
        verbose_name="Сотрудник / тренер",
    )
    action_type = models.CharField(
        "Тип действия",
        max_length=20,
        choices=TrainingCRMContactActionType.choices,
        default=TrainingCRMContactActionType.NOTE,
    )
    status_after = models.CharField(
        "Статус после действия",
        max_length=20,
        choices=TrainingCRMClientStatus.choices,
        blank=True,
    )
    next_contact_date = models.DateField("Назначен контакт на", null=True, blank=True)
    note = models.TextField("Комментарий", blank=True)
    created_at = models.DateTimeField("Когда", auto_now_add=True)

    class Meta:
        verbose_name = "Запись истории клиента"
        verbose_name_plural = "История контактов CRM"
        ordering = ["-created_at", "-pk"]

    def __str__(self) -> str:
        return f"{self.get_action_type_display()} — {self.client.full_name}"


class CoachBillingSettings(models.Model):
    """Глобальные настройки монетизации и тарифов для тренеров (singleton pk=1).

    По умолчанию ``tariffs_enabled=False``: кабинеты тренеров и размещение
    тренировок работают полностью бесплатно. Администратор может в любой момент
    включить тарифы, задать бесплатные квоты и условия доступа.
    """

    tariffs_enabled = models.BooleanField(
        "Включить платные тарифы для тренеров",
        default=False,
        help_text=(
            "Пока выключено — все кабинеты тренеров и публикация тренировок на сайте "
            "полностью бесплатны без каких-либо ограничений."
        ),
    )
    coach_cabinet_requires_tariff = models.BooleanField(
        "Требовать тариф для публикации профиля тренера",
        default=False,
        help_text=(
            "Действует только при включённых тарифах: без активной подписки тренер "
            "не сможет опубликовать профиль в разделе «Наши тренеры»."
        ),
    )
    training_publish_requires_tariff = models.BooleanField(
        "Требовать тариф для публикации тренировок",
        default=True,
        help_text=(
            "Действует только при включённых тарифах: количество одновременно "
            "опубликованных тренировок ограничивается тарифом тренера."
        ),
    )
    free_active_trainings_limit = models.PositiveSmallIntegerField(
        "Бесплатный лимит активных тренировок без подписки",
        default=0,
        help_text=(
            "Сколько активных тренировок тренер может держать опубликованными без "
            "оплаченного тарифа, когда тарифы включены (0 — ни одной без тарифа)."
        ),
    )
    trial_days_for_new_coaches = models.PositiveSmallIntegerField(
        "Пробный период для новых одобренных тренеров (дней)",
        default=0,
        help_text="Если больше 0 и тарифы включены — новым тренерам автоматически выдаётся пробная подписка.",
    )
    billing_notice_text = models.TextField(
        "Текст уведомления в кабинете тренера",
        blank=True,
        help_text=(
            "Необязательное пояснение для тренеров в разделе «Мои тренировки» при "
            "включённых тарифах."
        ),
    )
    contact_url_for_tariff = models.CharField(
        "Ссылка для подключения / оплаты тарифа",
        max_length=300,
        blank=True,
        help_text="Например, ссылка на страницу тарифов, Telegram администратора или форму оплаты.",
    )
    updated_at = models.DateTimeField("Обновлено", auto_now=True)

    class Meta:
        verbose_name = "Настройки тарифов тренеров"
        verbose_name_plural = "Настройки тарифов"

    def __str__(self) -> str:
        mode = "Тарифы включены" if self.tariffs_enabled else "Бесплатный режим"
        return f"Монетизация тренеров ({mode})"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Гарантировать единственный экземпляр настроек с ``pk=1``."""
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls) -> "CoachBillingSettings":
        """Загрузить или создать единственную запись настроек тарифов тренеров."""
        obj, _ = cls.objects.get_or_create(pk=1)
        return cast("CoachBillingSettings", obj)


class CoachTariffPlan(models.Model):
    """Тарифный план для тренеров и размещения их тренировок."""

    name = models.CharField("Название тарифа", max_length=120)
    slug = models.SlugField("Код тарифа", unique=True)
    description = models.TextField("Описание возможностей", blank=True)
    price_monthly = models.DecimalField(
        "Стоимость за период (₽)",
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    duration_days = models.PositiveIntegerField(
        "Длительность периода (дней)",
        default=30,
    )
    price_per_training = models.DecimalField(
        "Стоимость за 1 тренировку (₽)",
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
        help_text="Информационная или поштучная ставка за размещение дополнительной тренировки.",
    )
    max_active_trainings = models.PositiveSmallIntegerField(
        "Лимит активных тренировок (0 = безлимит)",
        default=0,
    )
    allows_profile_publication = models.BooleanField(
        "Публикация профиля в «Наши тренеры»",
        default=True,
    )
    includes_priority_listing = models.BooleanField(
        "Приоритет в каталоге",
        default=False,
    )
    includes_crm_access = models.BooleanField(
        "Получение заявок с платформы",
        default=True,
    )
    is_default_free = models.BooleanField(
        "Базовый план по умолчанию",
        default=False,
    )
    is_active = models.BooleanField("Активен", default=True)
    sort_order = models.PositiveSmallIntegerField("Порядок", default=10)
    created_at = models.DateTimeField("Создан", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлён", auto_now=True)

    class Meta:
        verbose_name = "Тариф тренера"
        verbose_name_plural = "Тарифы тренеров"
        ordering = ["sort_order", "price_monthly", "name"]

    def __str__(self) -> str:
        if self.price_monthly and self.price_monthly > 0:
            return (
                f"{self.name} ({self.price_monthly:,.0f} ₽ / {self.duration_days} дн.)"
            )
        return f"{self.name} (0 ₽)"

    @property
    def limit_display(self) -> str:
        """Текстовое представление лимита активных тренировок."""
        if self.max_active_trainings == 0:
            return "Безлимит тренировок"
        return f"До {self.max_active_trainings} активн."


class CoachSubscriptionStatus(models.TextChoices):
    """Статусы подписки тренера на тариф."""

    ACTIVE = "active", "Активна"
    TRIAL = "trial", "Пробный период"
    PAUSED = "paused", "Приостановлена"
    EXPIRED = "expired", "Истекла"
    CANCELLED = "cancelled", "Отменена"


class CoachSubscription(models.Model):
    """Назначенная подписка конкретного тренера на тарифный план."""

    coach_id: int
    plan_id: int | None
    created_by_id: int | None

    coach = models.ForeignKey(
        Coach,
        on_delete=models.CASCADE,
        related_name="subscriptions",
        verbose_name="Тренер",
    )
    plan = models.ForeignKey(
        CoachTariffPlan,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="subscriptions",
        verbose_name="Тарифный план",
    )
    status = models.CharField(
        "Статус",
        max_length=20,
        choices=CoachSubscriptionStatus.choices,
        default=CoachSubscriptionStatus.ACTIVE,
        db_index=True,
    )
    price_paid = models.DecimalField(
        "Оплачено (₽)",
        max_digits=10,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    started_at = models.DateTimeField("Дата начала", default=timezone.now)
    expires_at = models.DateTimeField(
        "Действует до",
        null=True,
        blank=True,
        help_text="Оставьте пустым для бессрочного действия.",
    )
    max_active_trainings_override = models.PositiveSmallIntegerField(
        "Индивидуальный лимит тренировок",
        null=True,
        blank=True,
        help_text="Если указано — переопределяет лимит тарифа (0 = безлимит).",
    )
    is_free_grant = models.BooleanField(
        "Бесплатная льгота от администратора",
        default=False,
        help_text="Полный бесплатный доступ для этого тренера даже при включённых тарифах.",
    )
    auto_renew = models.BooleanField("Автопродление", default=False)
    admin_note = models.TextField("Комментарий администратора", blank=True)
    created_by = models.ForeignKey(
        "users.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="granted_coach_subscriptions",
        verbose_name="Назначил",
    )
    created_at = models.DateTimeField("Создана", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлена", auto_now=True)

    class Meta:
        verbose_name = "Подписка тренера"
        verbose_name_plural = "Подписки тренеров"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        plan_name = (
            self.plan.name
            if self.plan_id and self.plan
            else ("Льготный доступ" if self.is_free_grant else "Без плана")
        )
        return f"{self.coach.name} — {plan_name} ({self.get_status_display()})"

    def is_currently_valid(self, now: Any | None = None) -> bool:
        """Проверить, действует ли подписка на указанный момент времени."""
        check_time = now or timezone.now()
        if self.status not in {
            CoachSubscriptionStatus.ACTIVE,
            CoachSubscriptionStatus.TRIAL,
        }:
            return False
        if self.started_at and self.started_at > check_time:
            return False
        if self.expires_at is not None and self.expires_at < check_time:
            return False
        return True

    def effective_max_active_trainings(self) -> int:
        """Вернуть итоговый лимит активных тренировок (0 означает безлимит)."""
        if self.is_free_grant:
            if self.max_active_trainings_override is not None:
                return int(self.max_active_trainings_override)
            return 0
        if self.max_active_trainings_override is not None:
            return int(self.max_active_trainings_override)
        if self.plan_id and self.plan is not None:
            return int(self.plan.max_active_trainings)
        return 0
