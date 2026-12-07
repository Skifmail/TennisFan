"""
Training models for adult tennis training.
"""

import logging
from typing import Any, cast

from django.db import models
from django.db.models.fields.files import ImageFieldFile
from django.utils import timezone

from apps.content.utils import SLUG_MAX_LENGTH
from apps.core.contact_utils import (
    build_max_url,
    build_telegram_url,
    build_whatsapp_url,
    get_max_display_contact,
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

    requested_coach_id: int | None
    assigned_coach_id: int | None
    assigned_by_id: int | None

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
