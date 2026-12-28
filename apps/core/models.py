"""
Core models.
"""

import secrets
from datetime import timedelta
from typing import ClassVar, cast

from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.db import models, transaction
from django.utils import timezone

from apps.core.geo import GeoRegion, normalize_geo_text
from apps.core.localities import SettlementType, format_locality_label
from apps.core.support_uploads import private_support_storage, support_image_path

# ---------------------------------------------------------------------------
# Новая система обратной связи через Telegram (пользователь ↔ админ в Telegram)
# ---------------------------------------------------------------------------


class UserTelegramLink(models.Model):
    """
    Связь пользователя сайта с Telegram chat_id.
    Telegram не позволяет писать пользователю первым — пользователь должен
    хотя бы раз написать боту (например /start с токеном с сайта).
    """

    BINDING_TOKEN_LIFETIME: ClassVar[timedelta] = timedelta(hours=24)

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="telegram_link",
    )
    telegram_chat_id = models.BigIntegerField(
        "Telegram chat_id (бот поддержки)",
        null=True,
        blank=True,
        unique=True,
        db_index=True,
        help_text="Используется ботом поддержки для ответов пользователю.",
    )
    user_bot_chat_id = models.BigIntegerField(
        "Chat ID для пользовательского бота",
        null=True,
        blank=True,
        unique=True,
        db_index=True,
        help_text="Заполняется только после /start в чате с ботом уведомлений (кнопка «Подключить» на профиле).",
    )
    binding_token = models.CharField(
        "Токен привязки (для t.me/bot?start=TOKEN)",
        max_length=64,
        blank=True,
        null=True,
        unique=True,
        db_index=True,
        help_text="Пусто/NULL = токен не выдан или уже использован. Уникален, чтобы один токен не привязал двух пользователей.",
    )
    token_created_at = models.DateTimeField("Когда создан токен", null=True, blank=True)
    created_at = models.DateTimeField("Создано", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)

    class Meta:
        verbose_name = "привязка Telegram"
        verbose_name_plural = "привязки Telegram"

    def __str__(self):
        return f"{self.user} → {self.telegram_chat_id or 'не привязан'}"

    @transaction.atomic
    def get_or_create_binding_token(self) -> str:
        """Выдать свежий одноразовый токен под блокировкой сохранённой привязки."""
        fresh = type(self).objects.select_for_update().get(pk=self.pk)
        now = timezone.now()
        if not (
            fresh.binding_token
            and fresh.token_created_at
            and timedelta(0)
            <= now - fresh.token_created_at
            < self.BINDING_TOKEN_LIFETIME
        ):
            fresh.binding_token = secrets.token_urlsafe(32)
            fresh.token_created_at = now
            fresh.save(
                update_fields=["binding_token", "token_created_at", "updated_at"]
            )
        self.binding_token = fresh.binding_token
        self.token_created_at = fresh.token_created_at
        self.user_bot_chat_id = fresh.user_bot_chat_id
        token: str = fresh.binding_token
        return token

    def migrate_guest_messages(self):
        """
        Заглушка для обратной совместимости.

        Returns:
            int: Всегда 0, так как Telegram-support удален.
        """
        return 0


class TelegramTransferConsentLog(models.Model):
    """
    Журнал согласий на передачу данных в Telegram.
    Хранит юридически значимые атрибуты согласия для возможных споров/проверок.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="telegram_transfer_consents",
    )
    consent_version = models.CharField(
        "Версия текста согласия",
        max_length=32,
        default="v1",
        db_index=True,
    )
    ip_address = models.GenericIPAddressField(
        "IP-адрес",
        null=True,
        blank=True,
    )
    user_agent = models.TextField("User-Agent", blank=True, default="")
    consented_at = models.DateTimeField("Дата и время согласия", auto_now_add=True)

    class Meta:
        ordering = ["-consented_at"]
        verbose_name = "согласие на передачу данных в Telegram"
        verbose_name_plural = "согласия на передачу данных в Telegram"

    def __str__(self):
        return (
            f"{self.user} / {self.consent_version} / {self.consented_at:%d.%m.%Y %H:%M}"
        )


class LegalAcceptanceLog(models.Model):
    """Журнал фиксации согласий и акцептов юридических документов.

    Модель хранит подтверждение того, что пользователь принял конкретный
    юридический документ: согласие на обработку ПДн, политику
    конфиденциальности, публичную оферту и т.д.

    Attributes:
        user: Аккаунт субъекта либо None после его удаления.
        document_slug: Документ, к которому относится событие.
        document_version: Принятая редакция, не заменяемая текущей.
        source: Сценарий подтверждения, отзыва или проверки оператором.
        metadata: Снимки документов, субъекта и контекста для новых событий.
        accepted_at: Время фиксации события журналом.
    """

    class DocumentSlug(models.TextChoices):
        """Поддерживаемые типы юридических документов."""

        PERSONAL_DATA = "personal-data", "Согласие на обработку ПДн"
        PRIVACY = "privacy", "Политика конфиденциальности"
        OFFER = "offer", "Публичная оферта"
        TERMS = "terms", "Пользовательское соглашение"
        SOCIAL_PERSONAL_DATA = (
            "social-personal-data",
            "Согласие на обработку ПДн для соцвхода",
        )
        CHAT_PERSONAL_DATA = "chat-personal-data", "Согласие на обработку ПДн для чата"
        CHAT_RULES = "chat-rules", "Правила городских чатов"
        CHAT_DISCLOSURE = "chat-disclosure", "Согласие на распространение данных в чате"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="legal_acceptances",
        verbose_name="Пользователь",
    )
    document_slug = models.CharField(
        "Документ",
        max_length=32,
        choices=DocumentSlug.choices,
        db_index=True,
    )
    document_version = models.CharField(
        "Версия документа",
        max_length=64,
        default="unknown",
        db_index=True,
    )
    source = models.CharField(
        "Источник акцепта",
        max_length=64,
        default="site",
        help_text="Например: registration, payment, profile.",
    )
    ip_address = models.GenericIPAddressField(
        "IP-адрес",
        null=True,
        blank=True,
    )
    user_agent = models.TextField("User-Agent", blank=True, default="")
    metadata = models.JSONField(
        "Дополнительные данные",
        default=dict,
        blank=True,
    )
    accepted_at = models.DateTimeField("Дата и время фиксации", auto_now_add=True)

    class Meta:
        ordering = ["-accepted_at"]
        verbose_name = "фиксация согласия с документом"
        verbose_name_plural = "фиксации согласий с документами"

    def __str__(self) -> str:
        """Вернуть краткое представление записи журнала.

        Returns:
            str: Пользователь, документ и время фиксации.
        """
        return (
            f"{self.user} / {self.get_document_slug_display()} / "
            f"{self.accepted_at:%d.%m.%Y %H:%M}"
        )


class UserConsent(models.Model):
    """Запись о согласии пользователя с юридическим документом (платформа или клуб)."""

    class ConsentType(models.TextChoices):
        """Тип согласия для учёта и отчётности."""

        PLATFORM_OFFER = "platform_offer", "Публичная оферта платформы"
        PRIVACY_POLICY = "privacy_policy", "Политика конфиденциальности"
        CLUB_ORGANIZER_RULES = (
            "club_organizer_rules",
            "Правила для организаторов клубов",
        )
        CLUB_OFFER = "club_offer", "Оферта клуба"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="user_consents",
        verbose_name="Пользователь",
    )
    consent_type = models.CharField(
        "Тип согласия",
        max_length=64,
        choices=ConsentType.choices,
        db_index=True,
    )
    club = models.ForeignKey(
        "clubs.Club",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="user_consents",
        verbose_name="Клуб",
        help_text="Только для согласия с офертой клуба",
    )
    document_version = models.CharField("Версия документа", max_length=64)
    accepted_at = models.DateTimeField("Принято", auto_now_add=True)
    ip_address = models.GenericIPAddressField(
        "IP-адрес",
        null=True,
        blank=True,
    )
    user_agent = models.CharField(
        "User-Agent",
        max_length=500,
        blank=True,
        default="",
    )

    class Meta:
        verbose_name = "согласие пользователя"
        verbose_name_plural = "согласия пользователей"
        ordering = ["-accepted_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "consent_type", "document_version"],
                condition=models.Q(club__isnull=True),
                name="uniq_userconsent_platform",
            ),
            models.UniqueConstraint(
                fields=["user", "consent_type", "club", "document_version"],
                condition=models.Q(club__isnull=False),
                name="uniq_userconsent_club",
            ),
        ]

    def __str__(self) -> str:
        club_part = f" / {self.club_id}" if self.club_id else ""
        return (
            f"{self.user_id} / {self.consent_type}{club_part} / "
            f"v{self.document_version}"
        )


class SupportThread(models.Model):
    """
    Диалог поддержки между пользователем (или гостем) и администрацией.

    Хранит агрегированное состояние диалога и счетчики непрочитанных сообщений
    для каждой стороны.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="support_threads",
        null=True,
        blank=True,
        help_text="Зарегистрированный пользователь (null для гостя).",
    )
    guest_email = models.EmailField(
        "Email гостя",
        blank=True,
        help_text="Email гостя, если диалог создан без авторизации.",
    )
    guest_name = models.CharField(
        "Имя гостя",
        max_length=200,
        blank=True,
        help_text="Имя гостя, если диалог создан без авторизации.",
    )
    guest_session_key = models.CharField(
        "Ключ сессии гостя",
        max_length=64,
        blank=True,
        db_index=True,
        help_text="Используется для доступа гостя к своему диалогу из виджета.",
    )
    last_message_at = models.DateTimeField("Последнее сообщение", db_index=True)
    admin_unread_count = models.PositiveIntegerField(
        "Непрочитано админом",
        default=0,
    )
    user_unread_count = models.PositiveIntegerField(
        "Непрочитано пользователем",
        default=0,
    )
    is_closed = models.BooleanField("Диалог закрыт", default=False)
    created_at = models.DateTimeField("Создано", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)

    class Meta:
        ordering = ["-last_message_at"]
        verbose_name = "диалог поддержки"
        verbose_name_plural = "диалоги поддержки"

    def __str__(self) -> str:
        if self.user_id:
            return f"Диалог #{self.pk} / user={self.user_id}"
        return f"Диалог #{self.pk} / guest={self.guest_email or 'unknown'}"


class SupportMessage(models.Model):
    """
    Сообщение в диалоге поддержки.
    """

    thread = models.ForeignKey(
        SupportThread,
        on_delete=models.CASCADE,
        related_name="messages",
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="support_messages",
        null=True,
        blank=True,
        help_text="Зарегистрированный пользователь (null для гостей)",
    )
    guest_name = models.CharField(
        "Имя гостя",
        max_length=200,
        blank=True,
        help_text="Имя незарегистрированного пользователя",
    )
    guest_contact = models.CharField(
        "Контакт гостя",
        max_length=200,
        blank=True,
        help_text="Email или телефон незарегистрированного пользователя",
    )
    subject = models.CharField("Тема", max_length=200, blank=True)
    text = models.TextField("Текст сообщения")
    is_from_admin = models.BooleanField("От администратора", default=False)
    created_at = models.DateTimeField("Создано", auto_now_add=True)
    edited_at = models.DateTimeField("Изменено", null=True, blank=True)
    bug_reply_to = models.ForeignKey(
        "BugReport",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="replies",
        verbose_name="Ответ на сообщение об ошибке",
    )

    class Meta:
        ordering = ["created_at"]
        verbose_name = "сообщение поддержки"
        verbose_name_plural = "сообщения поддержки"

    def __str__(self):
        if self.user:
            return f"#{self.pk} {'(админ)' if self.is_from_admin else ''} {self.user}"
        return f"#{self.pk} {'(админ)' if self.is_from_admin else ''} Гость: {self.guest_name or 'Без имени'}"


class BugReport(models.Model):
    """Обращение об ошибке, связанное с исходным сообщением диалога поддержки."""

    class Status(models.TextChoices):
        NEW = "new", "Новое"
        IN_PROGRESS = "in_progress", "В работе"
        RESOLVED = "resolved", "Исправлено"
        CLOSED = "closed", "Закрыто"

    message = models.OneToOneField(
        SupportMessage,
        on_delete=models.CASCADE,
        related_name="bug_report",
        verbose_name="Сообщение",
    )
    status = models.CharField(
        "Статус", choices=Status.choices, default=Status.NEW, max_length=16
    )
    page_url = models.CharField("Страница ошибки", max_length=1000, blank=True)
    created_at = models.DateTimeField("Получено", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        verbose_name = "сообщение об ошибке"
        verbose_name_plural = "Сообщения об ошибках"

    def __str__(self) -> str:
        return f"Ошибка №{self.pk} · {self.get_status_display()}"


class SupportAttachment(models.Model):
    """Закрытое изображение сообщения, доступное автору и сотрудникам поддержки."""

    message = models.ForeignKey(
        SupportMessage, on_delete=models.CASCADE, related_name="attachments"
    )
    image = models.ImageField(
        "Изображение", storage=private_support_storage, upload_to=support_image_path
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["pk"]
        verbose_name = "вложение поддержки"
        verbose_name_plural = "Вложения поддержки"


class SupportConversation(SupportThread):
    """
    Прокси-модель для отображения диалогов в Django Admin.
    """

    class Meta:
        proxy = True
        verbose_name = "диалог поддержки"
        verbose_name_plural = "диалоги поддержки"


# ---------------------------------------------------------------------------
# Старая модель обратной связи (виджет на сайте, ответы на сайте)
# ---------------------------------------------------------------------------


class Feedback(models.Model):
    """Обратная связь от пользователя. Сообщение уходит в Telegram админу; ответы хранятся здесь."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="feedback_messages",
    )
    subject = models.CharField("Тема", max_length=200, blank=True)
    message = models.TextField("Сообщение")
    created_at = models.DateTimeField("Создано", auto_now_add=True)
    telegram_message_id = models.BigIntegerField(
        "ID сообщения в Telegram",
        null=True,
        blank=True,
        help_text="Нужен для привязки ответа админа из Telegram.",
    )

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "обратная связь"
        verbose_name_plural = "обратная связь"

    def __str__(self):
        return f"#{self.pk} от {self.user} ({self.created_at:%d.%m.%Y %H:%M})"


class FeedbackReply(models.Model):
    """Ответ администратора на обратную связь (приходит из Telegram)."""

    feedback = models.ForeignKey(
        Feedback,
        on_delete=models.CASCADE,
        related_name="replies",
    )
    text = models.TextField("Текст ответа")
    created_at = models.DateTimeField("Создано", auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        verbose_name = "ответ на обратную связь"
        verbose_name_plural = "ответы на обратную связь"

    def __str__(self):
        return f"Ответ на #{self.feedback_id}: {self.text[:50]}..."


# ---------------------------------------------------------------------------
# Города для автодополнения (заполняется из кортов, тренеров, тренировок и т.д.)
# ---------------------------------------------------------------------------


class City(models.Model):
    """
    Справочник населённых пунктов для автодополнения в полях ввода.

    Исторически хранил только города. В РФ в том же поле указывают пгт, сёла,
    деревни, станицы, хутора и аулы — тип и регион нужны, чтобы отличать
    одноимённые пункты и показывать их в подсказках.
    """

    name = models.CharField("Название", max_length=100, db_index=True)
    settlement_type = models.CharField(
        "Тип",
        max_length=20,
        choices=SettlementType.choices,
        default=SettlementType.CITY,
        db_index=True,
    )
    region = models.CharField(
        "Регион",
        max_length=100,
        blank=True,
        default="",
        help_text="Субъект РФ, например: Архангельская область.",
    )
    lat = models.FloatField(
        "Широта",
        null=True,
        blank=True,
        help_text="Широта населённого пункта для отображения на карте.",
    )
    lng = models.FloatField(
        "Долгота",
        null=True,
        blank=True,
        help_text="Долгота населённого пункта для отображения на карте.",
    )

    class Meta:
        verbose_name = "населённый пункт"
        verbose_name_plural = "населённые пункты"
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["name", "region", "settlement_type"],
                name="core_city_name_region_type_uniq",
            )
        ]

    def __str__(self) -> str:
        return self.display_label()

    def display_label(self) -> str:
        """Подпись для автодополнения: город как есть, остальные типы с префиксом."""
        return format_locality_label(self.name, self.settlement_type, self.region)

    def suggestion_payload(self) -> dict[str, str]:
        """JSON-элемент для ``GET /api/cities/?q=``."""
        label = self.display_label()
        return {
            "name": str(self.name),
            "value": label,
            "label": label,
            "settlement_type": str(self.settlement_type),
            "region": str(self.region),
        }


# ---------------------------------------------------------------------------
# Районы Москвы и города области (редактируются в админке)
# ---------------------------------------------------------------------------


class GeoArea(models.Model):
    """Площадка проведения внутри региона: район Москвы или город области.

    Справочник редактируется в админке: маркетинг добавляет новые направления
    без выпуска релиза. Тип площадки отдельным полем не хранится — он
    однозначно следует из региона.
    """

    region = models.CharField(
        "Регион",
        max_length=32,
        choices=GeoRegion.choices,
        db_index=True,
    )
    name = models.CharField(
        "Название",
        max_length=100,
        help_text="Например: Юг, Раменское.",
    )
    slug = models.SlugField(
        "Слаг",
        max_length=100,
        unique=True,
        help_text="Часть адреса страницы: yug, ramenskoe.",
    )
    aliases = models.TextField(
        "Варианты написания",
        blank=True,
        default="",
        help_text=(
            "По одному в строке. Используются для распознавания района "
            "в названиях турниров, например «ЮВАО» или «юго-восток»."
        ),
    )
    sort_order = models.PositiveSmallIntegerField(
        "Порядок",
        default=0,
        help_text="Определяет позицию в фильтрах и меню.",
    )
    is_active = models.BooleanField(
        "Показывать на сайте",
        default=True,
    )
    is_advertised = models.BooleanField(
        "Рекламное направление",
        default=False,
        help_text="Для площадки создаётся отдельная страница под рекламный трафик.",
    )

    class Meta:
        verbose_name = "район / город"
        verbose_name_plural = "Районы Москвы и города области"
        ordering = ["region", "sort_order", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["region", "name"],
                name="uniq_geoarea_region_name",
            ),
        ]

    def __str__(self) -> str:
        """Вернуть название площадки с регионом.

        Returns:
            str: Например «Юг (Москва)».
        """
        return f"{self.name} ({self.get_region_display()})"

    def get_alias_list(self) -> list[str]:
        """Вернуть варианты написания, приведённые к единому виду.

        Returns:
            list[str]: Название и все непустые псевдонимы.
        """
        raw = [self.name, *(self.aliases or "").splitlines()]
        return [normalize_geo_text(value) for value in raw if value.strip()]

    @classmethod
    def resolve_from_name(
        cls, text: str, region: str | None = None
    ) -> "GeoArea | None":
        """Найти площадку, упомянутую в произвольном тексте.

        Нужна для разбора уже созданных турниров: район указан только внутри
        названия, например «Турнир TennisFan Юг».

        Args:
            text: Текст для разбора, обычно название турнира.
            region: Ограничить поиск одним регионом, если он известен.

        Returns:
            GeoArea | None: Первая подходящая площадка либо None.
        """
        haystack = normalize_geo_text(text)
        if not haystack:
            return None

        queryset = cls.objects.filter(is_active=True)
        if region:
            queryset = queryset.filter(region=region)

        # Сначала длинные псевдонимы: «Юго-Восток» не должен проиграть «Юг».
        candidates = [
            (alias, area) for area in queryset for alias in area.get_alias_list()
        ]
        matched_area: GeoArea | None = None
        for alias, candidate in sorted(candidates, key=lambda item: -len(item[0])):
            if alias in haystack:
                matched_area = candidate
                break
        return matched_area


# ---------------------------------------------------------------------------
# Соцсети в футере (редактируются в админке)
# ---------------------------------------------------------------------------


class FooterSocialLink(models.Model):
    """
    Одна ссылка на соцсеть в футере: URL + иконка (загрузка SVG или путь в static).
    """

    name = models.CharField(
        "Название",
        max_length=100,
        help_text="Например: Telegram, ВКонтакте. Используется в подсказке (aria-label).",
    )
    url = models.URLField("Ссылка", max_length=500)
    icon = models.FileField(
        "Иконка (SVG)",
        upload_to="footer_social/",
        blank=True,
        help_text="Загрузите SVG-файл иконки. Либо укажите путь в поле «Путь к иконке».",
    )
    icon_path = models.CharField(
        "Путь к иконке в static",
        max_length=200,
        blank=True,
        help_text="Если иконка не загружена: путь относительно static, например images/VK.svg.",
    )
    requires_disclaimer = models.BooleanField(
        "Требует сноски *",
        default=False,
        help_text="Показать звёздочку у иконки и общий дисклеймер под соцсетями.",
    )
    order = models.PositiveSmallIntegerField("Порядок", default=0)

    class Meta:
        verbose_name = "ссылка на соцсеть"
        verbose_name_plural = "Соцсети"
        ordering = ["order", "id"]

    def __str__(self):
        return f"{self.name} ({self.url})"

    def get_icon_url(self):
        """URL иконки: загруженный файл или None (в шаблоне подставится static по icon_path)."""
        if self.icon:
            return self.icon.url
        return None


# ---------------------------------------------------------------------------
# Лента активности платформы (вечный журнал действий пользователей)
# ---------------------------------------------------------------------------


# Соответствие кода валюты её символу для компактного отображения сумм.
_CURRENCY_SYMBOLS: dict[str, str] = {
    "RUB": "₽",
    "USD": "$",
    "EUR": "€",
}


class PlatformActivityEvent(models.Model):
    """Событие активности на платформе.

    Единый журнал всех значимых действий пользователей и игроков: регистрации,
    оплаты (подписки, тарифы, турниры, донаты), внесение и подтверждение
    результатов матчей, регистрации на турниры, спарринги и т.д. Записи никогда
    не удаляются автоматически и используются для построения ленты активности
    на «Панели платформы».

    Имя действующего лица сохраняется отдельным снимком (``actor_name``), чтобы
    запись оставалась читаемой даже после удаления пользователя или смены ФИО.
    """

    class EventType(models.TextChoices):
        """Тип события для фильтрации и отображения в ленте."""

        REGISTRATION = "registration", "Регистрация"
        PAYMENT_SUBSCRIPTION = "payment_subscription", "Оплата подписки"
        PAYMENT_CLUB_PLAN = "payment_club_plan", "Оплата тарифа клуба"
        PAYMENT_CLUB_FEE = "payment_club_fee", "Оплата членского взноса"
        PAYMENT_TOURNAMENT = "payment_tournament", "Оплата турнира"
        PAYMENT_DONATION = "payment_donation", "Донат"
        TOURNAMENT_REGISTERED = "tournament_registered", "Регистрация на турнир"
        MATCH_RESULT_PROPOSED = "match_result_proposed", "Внесён результат матча"
        MATCH_RESULT_CONFIRMED = (
            "match_result_confirmed",
            "Подтверждён результат матча",
        )
        MATCH_RESULT_REJECTED = "match_result_rejected", "Отклонён результат матча"
        SPARRING_CREATED = "sparring_created", "Создан спарринг"
        SPARRING_APPLIED = "sparring_applied", "Отклик на спарринг"
        SPARRING_APPROVED = "sparring_approved", "Одобрен отклик на спарринг"
        SPARRING_REJECTED = "sparring_rejected", "Отклонён отклик на спарринг"
        SPARRING_INVITED = "sparring_invited", "Приглашение на спарринг"
        DOUBLES_CREATED = "doubles_created", "Создан парный спарринг"
        DOUBLES_JOIN_REQUESTED = "doubles_join_requested", "Заявка в парный спарринг"
        DOUBLES_JOIN_APPROVED = (
            "doubles_join_approved",
            "Одобрена заявка в парный спарринг",
        )
        DOUBLES_JOIN_REJECTED = (
            "doubles_join_rejected",
            "Отклонена заявка в парный спарринг",
        )
        CLUB_JOIN_REQUESTED = "club_join_requested", "Заявка в клуб"
        CLUB_JOINED = "club_joined", "Вступление в клуб"
        CLUB_JOIN_REJECTED = "club_join_rejected", "Отклонена заявка в клуб"
        COACH_APPLICATION = "coach_application", "Заявка на тренера"
        TRAINING_PUBLISHED = "training_published", "Опубликована тренировка"
        TRAINING_ENROLLED = "training_enrolled", "Запись на тренировку"
        COMMENT_ADDED = "comment_added", "Комментарий"
        SUBSCRIPTION_CANCELLED = "subscription_cancelled", "Отмена подписки"
        FANCOIN_CHARGE = "fancoin_charge", "Списание FAN-коинов"
        FANCOIN_REFUND = "fancoin_refund", "Возврат FAN-коинов"
        PHOTO_ADDED = "photo_added", "Добавлено фото"
        ADMIN_ANNOUNCEMENT = "admin_announcement", "Сообщение"

    #: Типы событий, относящиеся к оплатам (для подсветки и группировки в UI).
    PAYMENT_EVENT_TYPES = frozenset(
        {
            EventType.PAYMENT_SUBSCRIPTION,
            EventType.PAYMENT_CLUB_PLAN,
            EventType.PAYMENT_CLUB_FEE,
            EventType.PAYMENT_TOURNAMENT,
            EventType.PAYMENT_DONATION,
        }
    )

    #: События, которые можно показать всем посетителям главной страницы.
    PUBLIC_FEED_EVENT_TYPES = frozenset(
        {
            EventType.REGISTRATION,
            EventType.TOURNAMENT_REGISTERED,
            EventType.MATCH_RESULT_PROPOSED,
            EventType.MATCH_RESULT_CONFIRMED,
            EventType.SPARRING_CREATED,
            EventType.SPARRING_APPLIED,
            EventType.SPARRING_APPROVED,
            EventType.DOUBLES_CREATED,
            EventType.DOUBLES_JOIN_REQUESTED,
            EventType.DOUBLES_JOIN_APPROVED,
            EventType.CLUB_JOINED,
            EventType.TRAINING_PUBLISHED,
            EventType.TRAINING_ENROLLED,
            EventType.COMMENT_ADDED,
            EventType.PHOTO_ADDED,
            EventType.ADMIN_ANNOUNCEMENT,
        }
    )

    event_type = models.CharField(
        "Тип события",
        max_length=40,
        choices=EventType.choices,
        db_index=True,
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="platform_activity_events",
        verbose_name="Пользователь",
        help_text="Кто совершил действие. NULL — системное событие или удалённый пользователь.",
    )
    actor_name = models.CharField(
        "Имя на момент события",
        max_length=255,
        blank=True,
        db_index=True,
        help_text="Снимок ФИО/email действующего лица, сохраняется навсегда.",
    )
    actor_role = models.CharField(
        "Статус пользователя",
        max_length=32,
        blank=True,
        default="",
        help_text="Снимок роли действующего лица: Игрок, Тренер, Админ и т.д.",
    )
    description = models.CharField(
        "Описание действия",
        max_length=500,
        blank=True,
    )
    amount = models.DecimalField(
        "Сумма",
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Заполняется только для событий-оплат.",
    )
    currency = models.CharField(
        "Валюта",
        max_length=8,
        default="RUB",
        blank=True,
    )
    target_url = models.CharField(
        "Ссылка на объект",
        max_length=500,
        blank=True,
        help_text="Относительный URL связанного объекта (матч, турнир и т.д.).",
    )
    metadata = models.JSONField(
        "Дополнительные данные",
        default=dict,
        blank=True,
    )
    dedupe_key = models.CharField(
        "Ключ дедупликации",
        max_length=120,
        blank=True,
        default="",
        db_index=True,
        help_text="Стабильный ключ источника события для защиты от дубликатов.",
    )
    created_at = models.DateTimeField(
        "Когда произошло",
        default=timezone.now,
        db_index=True,
    )

    class Meta:
        verbose_name = "событие активности"
        verbose_name_plural = "лента активности платформы"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["event_type", "created_at"]),
            models.Index(fields=["actor", "created_at"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["dedupe_key"],
                condition=models.Q(dedupe_key__gt=""),
                name="uniq_activity_dedupe_key",
            ),
        ]

    def __str__(self) -> str:
        """Вернуть краткое строковое представление события.

        Returns:
            str: Дата, имя действующего лица и тип события.
        """
        return (
            f"{self.created_at:%d.%m.%Y %H:%M} / {self.actor_name or 'Система'} / "
            f"{self.get_feed_badge()}"
        )

    def sparring_kind(self) -> str:
        """Вернуть вид спарринга, если событие его различает.

        Берётся из ``metadata['sparring_kind']``, а для старых записей — из
        текста описания, где вид указан в скобках.

        Returns:
            str: ``team``, ``classic`` или пустая строка.
        """
        meta = self.metadata if isinstance(self.metadata, dict) else {}
        kind = str(meta.get("sparring_kind") or "")
        if kind in {"team", "classic"}:
            return kind
        text = self.description or ""
        if "Командный" in text:
            return "team"
        if "Парный 2" in text or "2×2" in text:
            return "classic"
        return ""

    def get_feed_badge(self) -> str:
        """Вернуть подпись бейджа с учётом вида спарринга.

        Для командного спарринга общая подпись «парный» заменяется на
        «командный», чтобы бейдж совпадал с текстом события.

        Returns:
            str: Текст бейджа.
        """
        if self.sparring_kind() != "team":
            return str(self.get_event_type_display())
        labels = {
            self.EventType.DOUBLES_CREATED: "Создан командный спарринг",
            self.EventType.DOUBLES_JOIN_REQUESTED: "Заявка в командный спарринг",
            self.EventType.DOUBLES_JOIN_APPROVED: (
                "Одобрена заявка в командный спарринг"
            ),
            self.EventType.DOUBLES_JOIN_REJECTED: (
                "Отклонена заявка в командный спарринг"
            ),
        }
        return labels.get(self.event_type, str(self.get_event_type_display()))

    def _actor_gender(self) -> str:
        """Определить пол действующего лица без лишних обращений к БД.

        Returns:
            str: ``"female"``, ``"male"`` либо пустая строка.
        """
        if not self.actor_id and "actor" not in self._state.fields_cache:
            return ""
        from apps.core.activity import resolve_actor_gender

        try:
            return resolve_actor_gender(self.actor)
        except Exception:  # noqa: BLE001
            return ""

    def get_feed_description(self) -> str:
        """Вернуть описание события с согласованным видом спарринга и полом игрока.

        Старые записи создания выглядят как «парный спарринг (Командный
        спарринг)». Для ленты это сворачивается в одну формулировку, а ведущий
        глагол согласуется с полом игрока.

        Returns:
            str: Текст описания.
        """
        from apps.core.activity import inflect_activity_description

        kind = self.sparring_kind()
        if self.event_type == self.EventType.DOUBLES_CREATED and kind == "team":
            base = "Создал командный спарринг"
        elif self.event_type == self.EventType.DOUBLES_CREATED and kind == "classic":
            base = "Создал парный спарринг"
        else:
            base = str(self.description or "")
        return inflect_activity_description(
            base,
            gender=self._actor_gender(),
            event_type=self.event_type,
        )

    def get_public_feed_description(self) -> str:
        """Вернуть публичный текст, скрывая выбранную тренировку в старых и новых записях."""
        if self.event_type == self.EventType.TRAINING_ENROLLED:
            from apps.core.activity import inflect_activity_description

            return inflect_activity_description(
                "Записался на тренировку",
                gender=self._actor_gender(),
                event_type=self.event_type,
            )
        return self.get_feed_description()

    def get_actor_display(self) -> str:
        """Вернуть имя действующего лица для отображения в ленте.

        Returns:
            str: Снимок имени, либо актуальное имя пользователя, либо «Система».
        """
        if self.actor_name:
            return str(self.actor_name)
        if self.actor_id:
            from apps.users.display import format_user_display_name

            name = format_user_display_name(self.actor)
            if name:
                return name
        return "Система"

    def get_role_modifier(self) -> str:
        """Вернуть CSS-модификатор бейджа статуса пользователя.

        Returns:
            str: Суффикс класса «admin», «coach», «club_organizer», «player»
            или «default».
        """
        role_map: dict[str, str] = {
            "Админ": "admin",
            "Тренер": "coach",
            "Организатор клуба": "club_organizer",
            "Игрок": "player",
        }
        return role_map.get(self.actor_role or "", "default")

    @property
    def is_payment(self) -> bool:
        """Является ли событие оплатой.

        Returns:
            bool: True, если тип события относится к оплатам.
        """
        return self.event_type in self.PAYMENT_EVENT_TYPES

    def get_tone(self) -> str:
        """Вернуть визуальный тон события для подсветки бейджа в UI.

        Returns:
            str: Один из «payment», «registration», «match», «tournament»,
            «sparring», «photo», «announcement», «default».
        """
        et = self.EventType
        if self.is_payment:
            return "payment"
        if self.event_type in {
            et.MATCH_RESULT_REJECTED,
            et.SPARRING_REJECTED,
            et.DOUBLES_JOIN_REJECTED,
            et.CLUB_JOIN_REJECTED,
            et.SUBSCRIPTION_CANCELLED,
        }:
            return "rejected"
        if self.event_type == et.REGISTRATION:
            return "registration"
        if self.event_type in {
            et.MATCH_RESULT_PROPOSED,
            et.MATCH_RESULT_CONFIRMED,
        }:
            return "match"
        if self.event_type == et.TOURNAMENT_REGISTERED:
            return "tournament"
        if self.event_type in {
            et.SPARRING_CREATED,
            et.SPARRING_APPLIED,
            et.SPARRING_APPROVED,
            et.SPARRING_INVITED,
            et.DOUBLES_CREATED,
            et.DOUBLES_JOIN_REQUESTED,
            et.DOUBLES_JOIN_APPROVED,
        }:
            return "sparring"
        if self.event_type in {
            et.CLUB_JOIN_REQUESTED,
            et.CLUB_JOINED,
        }:
            return "club"
        if self.event_type in {
            et.COACH_APPLICATION,
            et.TRAINING_PUBLISHED,
            et.TRAINING_ENROLLED,
        }:
            return "training"
        if self.event_type == et.COMMENT_ADDED:
            return "comment"
        if self.event_type == et.PHOTO_ADDED:
            return "photo"
        if self.event_type == et.ADMIN_ANNOUNCEMENT:
            return "announcement"
        if self.event_type in {
            et.FANCOIN_CHARGE,
            et.FANCOIN_REFUND,
        }:
            return "fancoin"
        return "default"

    def shows_brand_actor(self) -> bool:
        """Нужно ли вместо ФИО показывать бейдж TennisFan.

        Returns:
            bool: True для официальных сообщений платформы.
        """
        return bool(self.event_type == self.EventType.ADMIN_ANNOUNCEMENT)

    def get_public_target_url(self) -> str:
        """Вернуть публичную ссылку, скрывая адреса админки и выбранной тренировки.

        Returns:
            str: Относительный URL для посетителей сайта либо пустая строка.
        """
        if self.event_type == self.EventType.TRAINING_ENROLLED:
            return ""
        url = (self.target_url or "").strip()
        if not url:
            return ""
        if url.startswith("/admin/") or url.startswith("admin/"):
            return ""
        return url

    def get_actor_profile_url(self) -> str:
        """Вернуть URL публичного профиля действующего лица.

        Returns:
            str: Ссылка на профиль игрока либо пустая строка.
        """
        actor = self.actor
        if self.shows_brand_actor() or actor is None:
            return ""
        player = getattr(actor, "player", None)
        if player is None or getattr(player, "is_bye", False):
            return ""
        from django.urls import reverse

        try:
            return str(reverse("profile", kwargs={"pk": player.pk}))
        except Exception:  # noqa: BLE001
            return ""

    def get_amount_display(self) -> str:
        """Отформатировать сумму с символом валюты.

        Returns:
            str: Например «1 500 ₽» или пустая строка, если суммы нет.
        """
        if self.amount is None:
            return ""
        symbol = _CURRENCY_SYMBOLS.get(self.currency, self.currency or "")
        # Целые суммы показываем без копеек, дробные — с двумя знаками.
        if self.amount == self.amount.to_integral_value():
            amount_str = f"{int(self.amount):,}".replace(",", " ")
        else:
            amount_str = f"{self.amount:.2f}"
        return f"{amount_str} {symbol}".strip()


class PlatformDashboardSeen(models.Model):
    """Отметка последнего просмотра панели управления staff-пользователем.

    Используется для индикатора новых событий в ленте активности: события,
    созданные после ``seen_at``, считаются непросмотренными.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="platform_dashboard_seen",
        verbose_name="Пользователь",
    )
    last_seen_event_id = models.PositiveBigIntegerField(
        "ID последнего просмотренного события",
        default=0,
        help_text="События с большим id считаются непросмотренными.",
    )
    seen_at = models.DateTimeField(
        "Последний просмотр",
        default=timezone.now,
    )

    class Meta:
        verbose_name = "просмотр панели управления"
        verbose_name_plural = "просмотры панели управления"

    def __str__(self) -> str:
        """Вернуть краткое представление отметки просмотра.

        Returns:
            str: Email пользователя и время последнего просмотра.
        """
        return f"{self.user_id} @ {self.seen_at:%d.%m.%Y %H:%M}"


class AdminActionLog(LogEntry):
    """Прокси-модель для просмотра полного журнала действий Django admin."""

    class Meta:
        proxy = True
        verbose_name = "Действие в админке"
        verbose_name_plural = "Журнал действий"
        ordering = ("-action_time", "-pk")

    def __str__(self) -> str:
        """Вернуть краткое представление записи журнала.

        Returns:
            str: Объект и время действия.
        """
        return f"{self.object_repr} ({self.action_time:%d.%m.%Y %H:%M})"


class OutboundEmail(models.Model):
    """Журнал исходящих электронных писем платформы.

    Args:
        models.Model: Базовый класс ORM.
    """

    class Status(models.TextChoices):
        """Статус отправки письма."""

        SENT = "sent", "Отправлено"
        FAILED = "failed", "Ошибка"

    class Category(models.TextChoices):
        """Раздел письма для фильтрации в админке."""

        REGISTRATION = "registration", "Регистрация и подтверждение почты"
        NEW_TOURNAMENT = "new_tournament", "Новые турниры"
        TOURNAMENT = "tournament", "Турниры"
        SUBSCRIPTION = "subscription", "Подписки и платежи"
        SECURITY = "security", "Безопасность"
        CLUBS = "clubs", "Клубы"
        SUPPORT = "support", "Поддержка"
        OTHER = "other", "Прочие"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="outbound_emails",
        verbose_name="Пользователь",
    )
    to_email = models.EmailField("Кому", db_index=True)
    from_email = models.CharField("От кого", max_length=254, blank=True)
    subject = models.CharField("Тема", max_length=998, blank=True)
    body_text = models.TextField("Текст", blank=True)
    body_html = models.TextField("HTML", blank=True)
    category = models.CharField(
        "Раздел",
        max_length=32,
        choices=Category.choices,
        default=Category.OTHER,
        db_index=True,
    )
    status = models.CharField(
        "Статус",
        max_length=16,
        choices=Status.choices,
        default=Status.SENT,
        db_index=True,
    )
    error_message = models.TextField("Ошибка", blank=True)
    sent_at = models.DateTimeField("Отправлено", default=timezone.now, db_index=True)

    class Meta:
        verbose_name = "Электронное письмо"
        verbose_name_plural = "Все письма"
        ordering = ("-sent_at", "-id")

    def __str__(self) -> str:
        """Краткое описание письма для админки.

        Returns:
            str: Тема, получатель и время.
        """
        subject = self.subject or "(без темы)"
        return f"{subject} → {self.to_email} ({self.sent_at:%d.%m.%Y %H:%M})"


class RegistrationOutboundEmail(OutboundEmail):
    """Прокси: письма регистрации и подтверждения email."""

    class Meta:
        proxy = True
        verbose_name = "Письмо регистрации"
        verbose_name_plural = "Регистрация и подтверждение почты"


class NewTournamentOutboundEmail(OutboundEmail):
    """Прокси: уведомления о новых турнирах."""

    class Meta:
        proxy = True
        verbose_name = "Письмо о новом турнире"
        verbose_name_plural = "Новые турниры"


class TournamentOutboundEmail(OutboundEmail):
    """Прокси: письма по турнирам (оплата, отмена, напоминания)."""

    class Meta:
        proxy = True
        verbose_name = "Письмо по турниру"
        verbose_name_plural = "Турниры"


class SubscriptionOutboundEmail(OutboundEmail):
    """Прокси: подписки, платежи и донаты."""

    class Meta:
        proxy = True
        verbose_name = "Письмо подписки/платежа"
        verbose_name_plural = "Подписки и платежи"


class SecurityOutboundEmail(OutboundEmail):
    """Прокси: security-письма аккаунта."""

    class Meta:
        proxy = True
        verbose_name = "Письмо безопасности"
        verbose_name_plural = "Безопасность"


class ClubsOutboundEmail(OutboundEmail):
    """Прокси: клубные письма."""

    class Meta:
        proxy = True
        verbose_name = "Клубное письмо"
        verbose_name_plural = "Клубы"


class SupportOutboundEmail(OutboundEmail):
    """Прокси: письма поддержки."""

    class Meta:
        proxy = True
        verbose_name = "Письмо поддержки"
        verbose_name_plural = "Поддержка"


class OtherOutboundEmail(OutboundEmail):
    """Прокси: прочие письма без отдельного раздела."""

    class Meta:
        proxy = True
        verbose_name = "Прочее письмо"
        verbose_name_plural = "Прочие"


# ---------------------------------------------------------------------------
# Баннер технических работ на главной (переключается в админке «Ядро»)
# ---------------------------------------------------------------------------


class TechnicalWorksBanner(models.Model):
    """Глобальный переключатель баннера технических работ на главной странице."""

    is_enabled = models.BooleanField(
        "Показывать баннер технических работ",
        default=False,
        help_text=(
            "Баннер появляется только на главной странице сразу под панелью навигации."
        ),
    )

    class Meta:
        verbose_name = "баннер технических работ"
        verbose_name_plural = "Баннер технических работ"

    def __str__(self) -> str:
        """Вернуть текущее состояние баннера для админки.

        Returns:
            str: «Включён» или «Выключен».
        """
        return "Включён" if self.is_enabled else "Выключен"

    def save(self, *args: object, **kwargs: object) -> None:
        """Гарантирует singleton: pk всегда = 1.

        Args:
            *args: Позиционные аргументы ``Model.save``.
            **kwargs: Именованные аргументы ``Model.save``.

        Returns:
            None: Сохранение выполняется стандартным методом Django.
        """
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls) -> "TechnicalWorksBanner":
        """Загрузить или создать единственный экземпляр настроек баннера.

        Returns:
            TechnicalWorksBanner: Единственная запись настроек.
        """
        obj, _ = cls.objects.get_or_create(pk=1)
        return cast("TechnicalWorksBanner", obj)


class EmailDeliveryBanner(models.Model):
    """Глобальный переключатель баннера о проблемах с доставкой писем."""

    DEFAULT_MESSAGE = (
        "В данный момент наблюдаются проблемы с доставкой электронных писем "
        "по не зависящим от нас причинам на стороне почтового клиента. "
        "В связи с этим доставка электронных писем ограничена."
    )

    is_enabled = models.BooleanField(
        "Показывать баннер о проблемах с доставкой писем",
        default=False,
        help_text=(
            "Баннер появляется на главной странице и на странице регистрации "
            "сразу под панелью навигации."
        ),
    )
    message = models.TextField(
        "Текст баннера",
        default=DEFAULT_MESSAGE,
        help_text="Текст, который видят пользователи на баннере.",
    )

    class Meta:
        verbose_name = "баннер проблем с доставкой писем"
        verbose_name_plural = "Баннер проблем с доставкой писем"

    def __str__(self) -> str:
        """Вернуть текущее состояние баннера для админки.

        Returns:
            str: «Включён» или «Выключен».
        """
        return "Включён" if self.is_enabled else "Выключен"

    def save(self, *args: object, **kwargs: object) -> None:
        """Гарантирует singleton: pk всегда = 1.

        Args:
            *args: Позиционные аргументы ``Model.save``.
            **kwargs: Именованные аргументы ``Model.save``.

        Returns:
            None: Сохранение выполняется стандартным методом Django.
        """
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls) -> "EmailDeliveryBanner":
        """Загрузить или создать единственный экземпляр настроек баннера.

        Returns:
            EmailDeliveryBanner: Единственная запись настроек.
        """
        obj, _ = cls.objects.get_or_create(pk=1)
        return cast("EmailDeliveryBanner", obj)
