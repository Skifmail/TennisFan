"""
Tournament models: Tournaments, Matches, Ratings.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Case, IntegerField, When
from django.utils import timezone

from apps.core.geo import GeoRegion, city_uses_moscow_geo
from apps.core.sports import Sport
from apps.core.winner_photos import caption_indicates_winner
from apps.users.models import Player, SkillLevel
from config.validators import CompressImageFieldsMixin, validate_image_max_2mb

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager

    from apps.users.models import User


class TournamentType(models.TextChoices):
    """Types of tournaments."""

    REGULAR = "regular", "Регулярный"
    PLAYOFF = "playoff", "Плей-офф"
    CHAMPIONS_LEAGUE = "champions", "Лига чемпионов"
    CHALLENGER = "challenger", "Challenger"


class TournamentStatus(models.TextChoices):
    """Tournament status."""

    UPCOMING = "upcoming", "Предстоящий"
    ACTIVE = "active", "Активный"
    GROUP_STAGE = "group_stage", "Групповой этап"
    PLAYOFFS = "playoffs", "Плей-офф"
    COMPLETED = "completed", "Завершён"
    CANCELLED = "cancelled", "Отменён"


class TournamentGender(models.TextChoices):
    """Tournament gender category."""

    MALE = "male", "Мужчины"
    FEMALE = "female", "Женщины"
    OPEN = "open", "Любой"
    MIXED = "mixed", "Микст"  # только для парных: М + Ж в команде


class TournamentDuration(models.TextChoices):
    """Продолжительность проведения, независимая от формата сетки."""

    SINGLE_DAY = "single", "Однодневный"
    WEEKEND = "weekend", "Выходного дня"
    MULTI_DAY = "multi", "Многодневный"


class TournamentFormat(models.TextChoices):
    """Формат проведения турнира."""

    SINGLE_ELIMINATION = "single_elimination", "Олимпийский (до 1 поражения)"
    OLYMPIC_CONSOLATION = (
        "olympic_consolation",
        "Олимпийский (за все места)",
    )
    ROUND_ROBIN = "round_robin", "Круговой"
    WEEKEND_DAY = "weekend_day", "Группы + плей-офф"


MANUAL_PAIRING_FORMATS_NOTE = (
    "Выберите «Ручной формат», чтобы после старта самостоятельно добавлять этапы, "
    "выбирать участников и задавать порядок пар."
)


class PairingMode(models.TextChoices):
    """Способ формирования пар в турнире."""

    AUTO = "auto", "Автоматический"
    MANUAL = "manual", "Ручной"


class MatchFormat(models.TextChoices):
    """Формат матча для круговых турниров."""

    SET_6 = "1_set_6", "1 сет до 6 геймов"
    SET_TIEBREAK = "1_set_tiebreak", "1 сет с тай-брейком"
    BEST_OF_2 = "2_sets", "2 сета до победы"
    FAST4 = "fast4", "2 коротких сета + супертай-брейк"


class TournamentVariant(models.TextChoices):
    """Вариант турнира: одиночный или парный."""

    SINGLES = "singles", "Одиночный"
    DOUBLES = "doubles", "Парный"


_SKILL_ORDER_CASE = Case(
    When(category=SkillLevel.NOVICE, then=0),
    When(category=SkillLevel.AMATEUR, then=1),
    When(category=SkillLevel.EXPERIENCED, then=2),
    When(category=SkillLevel.ADVANCED, then=3),
    When(category=SkillLevel.PROFESSIONAL, then=4),
    default=99,
    output_field=IntegerField(),
)


class TournamentAllowedCategoryQuerySet(models.QuerySet):
    """
    QuerySet для допустимых категорий турнира.

    Сортировка по возрастанию уровня (Новичок → … → Профессионал).
    """

    def ordered_by_skill(self) -> TournamentAllowedCategoryQuerySet:
        """
        Возвращает queryset с сортировкой категорий от меньшего уровня к большему.

        Returns:
            TournamentAllowedCategoryQuerySet: Аннотированный и отсортированный queryset.
        """
        return cast(
            "TournamentAllowedCategoryQuerySet",
            self.annotate(_skill_order=_SKILL_ORDER_CASE).order_by(
                "tournament_id", "_skill_order", "pk"
            ),
        )


class TournamentAllowedCategoryManager(models.Manager):
    """
    Менеджер модели допустимых категорий.

    По умолчанию выборки упорядочены по уровню силы (SkillLevel), а не по строке ключа.
    """

    def get_queryset(self) -> TournamentAllowedCategoryQuerySet:
        """
        Возвращает queryset с сортировкой категорий по уровню.

        Returns:
            TournamentAllowedCategoryQuerySet: Базовый queryset для модели.
        """
        return TournamentAllowedCategoryQuerySet(
            self.model, using=self._db
        ).ordered_by_skill()


class TournamentAllowedCategory(models.Model):
    """
    Допустимые категории участников турнира (Новичок, Любитель и т.д.).
    У турнира может быть от 1 до 5 категорий; регистрироваться могут только игроки с одной из них.
    """

    tournament = models.ForeignKey(
        "Tournament",
        on_delete=models.CASCADE,
        related_name="allowed_categories",
        verbose_name="Турнир",
    )
    category = models.CharField(
        "Категория",
        max_length=20,
        choices=SkillLevel.choices,
    )

    objects = TournamentAllowedCategoryManager()

    class Meta:
        verbose_name = "Допустимая категория турнира"
        verbose_name_plural = "Допустимые категории турнира"
        unique_together = [("tournament", "category")]
        ordering: list[str] = []

    def __str__(self) -> str:
        return f"{self.tournament.name}: {self.get_category_display()}"


class Tournament(CompressImageFieldsMixin, models.Model):
    """Турнир с независимыми настройками сетки и продолжительности."""

    if TYPE_CHECKING:
        id: int
        club_id: int | None
        court_id: int | None
        geo_area_id: int | None
        allowed_categories: RelatedManager[TournamentAllowedCategory]
        onsite_payments: RelatedManager[TournamentOnsitePayment]
        entry_payments: RelatedManager[TournamentEntryPayment]
        postpayment_invoices: RelatedManager[TournamentPostpaymentInvoice]
        registration_coverages: RelatedManager[TournamentRegistrationCoverage]
        teams: RelatedManager[TournamentTeam]
        matches: RelatedManager[Match]
        tvd_groups: RelatedManager[TVDGroup]
        fan_results: RelatedManager[TournamentPlayerResult]

    name = models.CharField("Название", max_length=200)
    slug = models.SlugField("URL", unique=True)
    description = models.TextField("Описание", blank=True)
    regulation_extra = models.TextField(
        "Дополнительные положения регламента",
        blank=True,
        help_text=(
            "Необязательный текст: особые правила, мячи, судья, контакты на площадке. "
            "Попадает отдельным разделом в скачиваемый регламент."
        ),
    )
    city = models.CharField("Населённый пункт", max_length=100)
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
        related_name="tournaments",
        verbose_name="Район / город",
        help_text="Район Москвы или город области — по нему турнир попадает в рекламные страницы.",
    )
    court = models.ForeignKey(
        "courts.Court",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tournaments",
        verbose_name="Корт",
        help_text="Площадка проведения турнира (опционально).",
    )
    club = models.ForeignKey(
        "clubs.Club",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tournaments",
        verbose_name="Клуб",
        help_text="Клуб-организатор (пусто — общий турнир платформы).",
    )
    is_open_interclub = models.BooleanField(
        "Открытый межклубный",
        default=False,
        help_text="Другие клубы могут подавать заявки на участие (только тариф Про).",
    )

    # Subscription & Entry Fee fields
    entry_fee = models.DecimalField(
        "Вступительный взнос (руб)", max_digits=10, decimal_places=2, default=0
    )
    court_has_extra_fee = models.BooleanField(
        "Корт оплачивается отдельно",
        default=True,
        help_text=(
            "Показывает предупреждение рядом со вступительным взносом. "
            "Снимите галочку, если аренда корта включена во взнос."
        ),
    )
    is_one_day = models.BooleanField(
        "Однодневный турнир",
        default=False,
        help_text=(
            "Служебный признак для совместимости с оплатой. "
            "Синхронизируется с продолжительностью «Однодневный»."
        ),
    )
    allow_postpayment = models.BooleanField(
        "Постоплата",
        default=False,
        help_text=(
            "Разрешить регистрацию без немедленной оплаты вступительного взноса. "
            "При запуске окна участникам без оплаты отправляется ссылка. "
            "Срок задаётся длительностью окна, но у однодневного турнира "
            "заканчивается не позже объявленного времени начала игры."
        ),
    )
    allow_onsite_payment: models.BooleanField[bool, bool] = models.BooleanField(
        "Оплата на корте",
        default=False,
        help_text=(
            "Разрешить участнику выбрать оплату взноса на площадке. "
            "Регистрация не означает получение денег: организатор подтверждает его отдельно. "
            "Не создаёт долг постоплаты и не списывает FT."
        ),
    )
    postpayment_deadline_hours = models.PositiveSmallIntegerField(
        "Длительность окна постоплаты (часы)",
        default=12,
        help_text=(
            "Сколько часов есть на оплату после старта окна. "
            "По умолчанию 12; можно увеличить (например, до 24). "
            "У однодневного турнира окно ограничено временем начала игры. "
            "При изменении длительности или календаря сроки активных счетов "
            "пересчитываются от прежнего открытия окна."
        ),
    )
    postpayment_window_started_at = models.DateTimeField(
        "Старт окна постоплаты",
        null=True,
        blank=True,
        help_text=(
            "Фактическое время открытия окна (заполняется автоматически). "
            "Конец окна = открытие + длительность в часах, "
            "но у однодневного турнира не позже объявленного старта игры."
        ),
    )
    postpayment_preopen_notified_at = models.DateTimeField(
        "Когда отправлено напоминание перед запуском постоплаты",
        null=True,
        blank=True,
        help_text=(
            "Заполняется автоматически при отправке предварительного напоминания "
            "администратору за 2 часа до планового запуска окна постоплаты."
        ),
    )
    postpayment_decision_required_at = models.DateTimeField(
        "Когда истёк срок постоплаты (требуется решение)",
        null=True,
        blank=True,
        help_text=(
            "Заполняется автоматически при истечении срока постоплаты, если остались "
            "неоплаченные участники. Администратору отправляется разовое уведомление "
            "для ручного решения (принять на корте, исключить, запустить или отменить)."
        ),
    )
    is_retroactive = models.BooleanField(
        "Ретроактивное проведение (прошедший турнир)",
        default=False,
        help_text=(
            "Включается для прошедших или ранее отменённых турниров, проведённых "
            "вживую: отключает cron-автоматику, напоминания, просрочки и списание FT; "
            "уведомления уходят только по итогам после завершения турнира."
        ),
    )

    gender = models.CharField(
        "Категория по полу",
        max_length=10,
        choices=TournamentGender.choices,
        default=TournamentGender.MALE,
        help_text=(
            "Мужчины/Женщины — только указанный пол. "
            "Любой — любой пол (М против Ж, пары ММ против ЖЖ и т.д.). "
            "Микст — только для парных: в команде должны быть М + Ж."
        ),
    )
    duration = models.CharField(
        "Продолжительность",
        max_length=10,
        choices=TournamentDuration.choices,
        default=TournamentDuration.MULTI_DAY,
        help_text=(
            "Не зависит от формата сетки. Однодневный — все матчи в дату начала, "
            "рублёвый взнос с учётом скидок, постоплата до начала игры. Выходного дня — "
            "до двух дней подряд. Многодневный — дедлайны по числу дней на раунд."
        ),
    )
    tournament_type = models.CharField(
        "Тип турнира",
        max_length=20,
        choices=TournamentType.choices,
        default=TournamentType.REGULAR,
    )
    format = models.CharField(
        "Формат",
        max_length=20,
        choices=TournamentFormat.choices,
        default=TournamentFormat.SINGLE_ELIMINATION,
        help_text=(
            "Олимпийский (до 1 поражения): сетка на выбывание, посев по рейтингу, "
            "очки при вылете.\n"
            "Олимпийский (за все места): сетка с утешительным турниром.\n"
            "Круговой: все играют со всеми, итоговая таблица по очкам.\n"
            "Группы + плей-офф: групповой этап, затем плей-офф и утешительная сетка. "
            "Это отдельная структура, её нельзя получить, просто сделав турнир "
            "однодневным."
        ),
    )
    sport = models.CharField(
        "Вид спорта",
        max_length=20,
        choices=Sport.choices,
        default=Sport.TENNIS,
        db_index=True,
        help_text="Падел проводится парными командами и считает отдельный рейтинг.",
    )
    variant = models.CharField(
        "Вариант",
        max_length=20,
        choices=TournamentVariant.choices,
        default=TournamentVariant.SINGLES,
        help_text="Одиночный: 1 на 1. Парный: команды по 2 человека.",
    )
    status = models.CharField(
        "Статус",
        max_length=20,
        choices=TournamentStatus.choices,
        default=TournamentStatus.UPCOMING,
    )
    # DEPRECATED: points_winner / points_loser не используются в логике.
    # Поля оставлены в БД только для совместимости со старыми данными и миграциями.
    min_participants = models.PositiveIntegerField(
        "Минимальное количество участников",
        null=True,
        blank=True,
        help_text="Если к дедлайну регистрации меньше — админу уйдёт уведомление в Telegram; через 3 часа без продления турнир отменяется, лимиты регистраций возвращаются.",
    )
    max_participants = models.PositiveIntegerField(
        "Максимальное количество участников",
        null=True,
        blank=True,
        help_text="Для одиночных: обязателен для одноэтапной сетки и круговых. Оставьте пустым для неограниченного.",
    )
    min_teams = models.PositiveIntegerField(
        "Минимальное количество команд",
        null=True,
        blank=True,
        help_text="Для парных: если к дедлайну меньше — уведомление админу, через 3 ч без продления — отмена турнира.",
    )
    max_teams = models.PositiveIntegerField(
        "Максимальное количество команд",
        null=True,
        blank=True,
        help_text="Для парных: обязателен. Количество команд (пар) для регистрации.",
    )
    start_after_fill = models.BooleanField(
        "Старт после набора",
        default=False,
        help_text=(
            "Дата старта и дедлайн регистрации не задаются. "
            "При наборе минимума — письмо админу; при наборе максимума — "
            "автоматический запуск турнира и формирование сетки."
        ),
    )
    min_fill_reached_notified_at = models.DateTimeField(
        "Когда отправлено уведомление о наборе минимума",
        null=True,
        blank=True,
        help_text=(
            "Для режима «Старт после набора»: заполняется при первом "
            "достижении минимального состава."
        ),
    )
    insufficient_participants_notified_at = models.DateTimeField(
        "Когда отправлено уведомление о недостатке участников",
        null=True,
        blank=True,
        help_text="Заполняется автоматически при первом срабатывании; сбрасывается при продлении дедлайна.",
    )
    completion_notified_at = models.DateTimeField(
        "Когда отправлены письма об итогах",
        null=True,
        blank=True,
        help_text="Заполняется автоматически при первой рассылке после завершения турнира.",
    )
    bracket_generated = models.BooleanField(
        "Сетка сформирована",
        default=False,
        help_text="Сетка создана, участники зафиксированы, регистрация закрыта.",
    )
    pairing_mode = models.CharField(
        "Режим формирования пар",
        max_length=10,
        choices=PairingMode.choices,
        default=PairingMode.AUTO,
        editable=False,
        help_text=(
            "Автоматический — система сама строит сетку и распределяет пары. "
            "Ручной — организатор запускает турнир и сам составляет пары "
            "из зарегистрированных участников."
        ),
    )
    manual_pairing_auto_next_rounds = models.BooleanField(
        "Следующие круги распределять автоматически",
        default=True,
        help_text=(
            "Только для ручного режима: если включено, после первого круга "
            "система сама составит следующие пары по результатам матчей."
        ),
    )
    manual_started_at = models.DateTimeField(
        "Ручной запуск турнира",
        null=True,
        blank=True,
        help_text=(
            "Заполняется, когда организатор запускает турнир в ручном режиме. "
            "Матчи появляются после сохранения первого круга пар."
        ),
    )
    match_days_per_round = models.PositiveSmallIntegerField(
        "Дней на раунд (дедлайн матча)",
        default=7,
        help_text=(
            "Сколько дней у игроков на раунд многодневного турнира. "
            "В коротких турнирах дедлайны ограничены датами проведения."
        ),
    )

    start_date = models.DateField(
        "Дата начала",
        null=True,
        blank=True,
        help_text=(
            "Необязательна при режиме «Старт после набора» — "
            "дата проставится при автозапуске."
        ),
    )
    start_time: models.TimeField[time | str | None, time | None] = models.TimeField(
        "Время начала",
        null=True,
        blank=True,
        help_text=(
            "По часовому поясу сайта. Обязательно для однодневного турнира, "
            "в том числе при старте после набора."
        ),
    )
    end_date = models.DateField("Дата окончания", null=True, blank=True)
    registration_deadline = models.DateTimeField(
        "Дедлайн регистрации",
        null=True,
        blank=True,
        help_text=(
            "Не используется при режиме «Старт после набора» "
            "(запуск по набору участников)."
        ),
    )

    # Одноэтапная сетка / Олимпийская: очки за раунд (начисляются при вылете / в конце турнира)
    fan_points_r1 = models.PositiveSmallIntegerField("Очки за 1 круг", default=10)
    fan_points_r2 = models.PositiveSmallIntegerField("Очки за 2 круг", default=25)
    fan_points_sf = models.PositiveSmallIntegerField("Очки за полуфинал", default=45)
    fan_points_final = models.PositiveSmallIntegerField("Очки финалисту", default=70)
    fan_points_winner = models.PositiveSmallIntegerField("Очки победителю", default=100)

    # Круговой: формат матча
    match_format = models.CharField(
        "Формат матча",
        max_length=20,
        choices=MatchFormat.choices,
        blank=True,
        help_text="Для круговых турниров: 1 сет до 6, с тай-брейком, 2 сета или Fast4.",
    )

    image = models.ImageField(
        "Изображение",
        upload_to="tournaments/",
        blank=True,
        validators=[validate_image_max_2mb],
    )
    participants = models.ManyToManyField(
        Player, related_name="tournaments", blank=True, verbose_name="Участники"
    )

    created_at = models.DateTimeField("Создан", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлён", auto_now=True)

    class Meta:
        verbose_name = "Турнир"
        verbose_name_plural = "Турниры"
        ordering = ["-start_date"]
        indexes = [
            models.Index(fields=["status", "-start_date"]),
            models.Index(fields=["club", "status", "-start_date"]),
            models.Index(fields=["registration_deadline"]),
            models.Index(fields=["sport", "status", "-start_date"]),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.city})"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Поддержать старое создание с флагом без явной продолжительности.

        При загрузке из БД позиционные значения остаются нетронутыми:
        нормализация существующих записей выполняется отдельной миграцией.
        """
        if not args:
            if "duration" not in kwargs and kwargs.get("is_one_day"):
                kwargs["duration"] = TournamentDuration.SINGLE_DAY
            if "duration" in kwargs:
                kwargs["is_one_day"] = (
                    kwargs["duration"] == TournamentDuration.SINGLE_DAY
                )
        super().__init__(*args, **kwargs)

    def get_event_end_date(self) -> date | None:
        """Вернуть дату окончания с учётом выбранной продолжительности.

        Незаданные даты короткого турнира выводятся из даты начала. Старые
        противоречащие даты не перезаписываются; дедлайн всё равно ограничен
        одним или двумя днями проведения.
        """
        return self._event_end_date(self.start_date, self.end_date, self.duration)

    @staticmethod
    def _event_end_date(
        start: date | str | None, end: date | str | None, duration: str
    ) -> date | None:
        """Рассчитать конец события по эффективным, в том числе частично сохранённым полям."""
        if isinstance(start, str):
            start = date.fromisoformat(start)
        if isinstance(end, str):
            end = date.fromisoformat(end)
        if start is None or duration == TournamentDuration.MULTI_DAY:
            return end
        if duration == TournamentDuration.SINGLE_DAY:
            return start
        if duration == TournamentDuration.WEEKEND:
            latest = start + timedelta(days=1)
            return max(start, min(end or latest, latest))
        return end

    def is_singles(self) -> bool:
        """Check if tournament is singles (1v1)."""
        return getattr(self, "variant", "singles") == TournamentVariant.SINGLES

    def is_doubles(self) -> bool:
        """Check if tournament is doubles (2v2)."""
        return getattr(self, "variant", "singles") == TournamentVariant.DOUBLES

    def uses_manual_pairing(self) -> bool:
        """Проверить, выбран ли ручной режим формирования пар.

        Returns:
            bool: True, если организатор составляет пары сам.
        """
        return getattr(self, "pairing_mode", PairingMode.AUTO) == PairingMode.MANUAL

    def allows_nonstandard_result(self) -> bool:
        """Разрешены ли нестандартные результаты по договорённости.

        Правило действует в сетках на выбывание и в групповом этапе.
        В круговых и однодневных турнирах места определяются полным
        результатом матча, поэтому сокращённый счёт не принимается.
        """
        return self.format != TournamentFormat.ROUND_ROBIN and not self.is_one_day

    @property
    def public_format_label(self) -> str:
        """Вернуть выбранный организатором формат для публичной страницы."""
        return (
            "Ручной формат"
            if self.uses_manual_pairing()
            else str(self.get_format_display())
        )

    @property
    def postpayment_available(self) -> bool:
        """Проверить доступность постоплаты по правилам регистрации."""
        from .postpayment import tournament_allows_postpayment_registration

        return tournament_allows_postpayment_registration(self)

    def manual_pairing_has_started(self) -> bool:
        """Проверить, запущен ли турнир в ручном режиме.

        Returns:
            bool: True, если ручной запуск уже произошёл.
        """
        return self.uses_manual_pairing() and self.manual_started_at is not None

    def is_mixed_doubles(self) -> bool:
        """Check if tournament is mixed doubles (парный микст: мужчина + женщина в команде)."""
        return self.is_doubles() and self.gender == TournamentGender.MIXED

    @property
    def venue_is_pending(self) -> bool:
        """Место проведения ещё не зафиксировано.

        Пока идёт набор, организатор может не указывать корт: адрес
        появится после набора с учётом удобства участников.

        Returns:
            bool: True, если турнир набирается и корт не выбран.
        """
        return (
            self.status == TournamentStatus.UPCOMING
            and not self.bracket_generated
            and not self.court_id
        )

    @property
    def start_date_is_pending(self) -> bool:
        """Дата старта ещё не определена: набор не закрыт, сетки нет.

        В режиме «Старт после набора» даты не заданы явно. До формирования
        сетки также могут храниться технические значения (старт плюс год) —
        показывать их посетителю нельзя.

        Returns:
            bool: True, если вместо дат нужно показывать условие старта.
        """
        if self.status != TournamentStatus.UPCOMING or self.bracket_generated:
            return False
        if (
            self.start_after_fill and self.postpayment_window_started_at is None
        ) or self.start_date is None:
            return True
        # Старые формы сохраняли технический диапазон «начало плюс год».
        # Обычные объявленные даты видны уже во время набора.
        return bool(
            self.start_time is None
            and self.end_date
            and (self.end_date - self.start_date).days in (365, 366)
        )

    def get_start_datetime(self) -> datetime | None:
        """Вернуть объявленный старт в часовом поясе сайта без выдуманных часов."""
        if self.start_date is None or self.start_time is None:
            return None
        return cast(
            datetime,
            timezone.make_aware(
                datetime.combine(self.start_date, self.start_time),
                timezone.get_current_timezone(),
            ),
        )

    def is_full(self) -> bool:
        """Check if tournament has reached max participants/teams."""
        if self.is_doubles():
            if self.max_teams is None:
                return False
            return bool(
                self.teams.filter(player2__isnull=False).count() >= self.max_teams
            )
        if self.max_participants is None:
            return False
        return bool(self.participants.count() >= self.max_participants)

    def full_teams_count(self) -> int:
        """Количество полных команд (с партнёром) в парном турнире."""
        if not self.is_doubles():
            return 0
        return int(self.teams.filter(player2__isnull=False).count())

    def available_slots(self) -> int:
        """Get number of available slots (participants or teams)."""
        if self.is_doubles():
            if self.max_teams is None:
                return 0
            full_teams = self.teams.filter(player2__isnull=False).count()
            return int(max(0, self.max_teams - full_teams))
        if self.max_participants is None:
            return 0
        return int(max(0, self.max_participants - self.participants.count()))

    def get_current_fill_count(self) -> int:
        """Вернуть текущее количество зарегистрированных участников или полных пар."""
        if self.is_doubles():
            return self.full_teams_count()
        return int(self.participants.count())

    def get_min_fill_required(self) -> int | None:
        """Вернуть минимальный порог набора (участников или пар), если задан."""
        val = self.min_teams if self.is_doubles() else self.min_participants
        return int(val) if val is not None else None

    def get_max_fill_limit(self) -> int | None:
        """Вернуть максимальный лимит набора (участников или пар), если задан."""
        val = self.max_teams if self.is_doubles() else self.max_participants
        return int(val) if val is not None else None

    def has_minimum_participants(self) -> bool:
        """Проверить, достигнут ли минимальный состав для запуска или постоплаты."""
        min_required = self.get_min_fill_required()
        if not min_required:
            return True
        return self.get_current_fill_count() >= min_required

    def get_planned_postpayment_open_at(self) -> datetime | None:
        """Вернуть плановый момент автозапуска окна постоплаты.

        Если заданы ``start_date`` и ``start_time``, cron открывает окно за
        ``postpayment_deadline_hours`` до начала игры; иначе — после
        ``registration_deadline`` (если он указан и не включён ``start_after_fill``).
        """
        if not self.allow_postpayment:
            return None
        start_at = self.get_start_datetime()
        reg_deadline: datetime | None = self.registration_deadline
        if start_at is not None:
            open_at = start_at - timedelta(hours=self.get_postpayment_deadline_hours())
            if (
                not self.start_after_fill
                and reg_deadline is not None
                and reg_deadline < open_at
            ):
                return reg_deadline
            return open_at
        if not self.start_after_fill and reg_deadline is not None:
            return reg_deadline
        return None

    def get_postpayment_deadline_hours(self) -> int:
        """Вернуть длительность окна постоплаты в часах.

        Returns:
            int: Часы на оплату (минимум 1).
        """
        return max(1, int(self.postpayment_deadline_hours or 12))

    def get_postpayment_window_ends_at(
        self, *, started_at: datetime | None = None
    ) -> datetime | None:
        """Вернуть момент окончания окна постоплаты.

        Перед открытием можно передать его планируемый момент без сохранения.
        У однодневного турнира срок ограничен объявленным временем игры;
        без полного календаря или открытия действительного срока нет.
        """
        started = started_at or self.postpayment_window_started_at
        if started is None:
            return None
        ends_at = started + timedelta(hours=self.get_postpayment_deadline_hours())
        if self.duration == TournamentDuration.SINGLE_DAY:
            game_starts_at = self.get_start_datetime()
            if game_starts_at is None:
                return None
            ends_at = min(ends_at, game_starts_at)
        return ends_at

    def resolve_geography(self) -> None:
        """Определить регион и район/город, если они не заданы вручную.

        Порядок источников: название турнира (в московских названиях район зашит
        в текст), затем география корта. Уже заполненные поля не перезаписываются,
        поле ``Court.district`` не используется — данные в нём несогласованы.
        Для городов вне Москвы и области справочник не применяется: там живёт
        только поле ``city``.
        """
        if (self.city or "").strip() and not city_uses_moscow_geo(self.city):
            self.region = ""
            self.geo_area = None
            return
        if self.geo_area_id and self.region:
            return

        from apps.core.models import GeoArea

        area = self.geo_area
        if area is None:
            area = GeoArea.resolve_from_name(self.name, region=self.region or None)
        if area is None and self.court_id:
            court = self.court
            area = court.geo_area or GeoArea.resolve_from_name(
                court.city, region="moscow_oblast"
            )
        if area is None:
            area = GeoArea.resolve_from_name(self.city, region="moscow_oblast")

        if area is not None:
            self.geo_area = area
            if not self.region:
                self.region = area.region

    def get_calendar_errors(self) -> dict[str, str]:
        """Вернуть противоречия календаря для проверки и предупреждений в формах."""
        errors: dict[str, str] = {}
        if self.start_date and self.end_date:
            if self.end_date < self.start_date:
                errors["end_date"] = "Дата окончания не может быть раньше даты начала."
            elif (
                self.duration == TournamentDuration.SINGLE_DAY
                and self.end_date != self.start_date
            ):
                errors["end_date"] = (
                    "Однодневный турнир должен закончиться в дату начала."
                )
            elif (
                self.duration == TournamentDuration.WEEKEND
                and self.end_date > self.start_date + timedelta(days=1)
            ):
                errors["end_date"] = (
                    "Турнир выходного дня может длиться не больше двух дней подряд."
                )
        if self.start_date and self.registration_deadline:
            deadline = self.registration_deadline
            if timezone.is_naive(deadline):
                deadline = timezone.make_aware(deadline)
            if timezone.localtime(deadline).date() > self.start_date:
                errors["registration_deadline"] = (
                    "Дедлайн регистрации не может быть позже даты начала турнира."
                )
            elif (start_at := self.get_start_datetime()) and deadline > start_at:
                errors["registration_deadline"] = (
                    "Дедлайн регистрации не может быть позже времени начала турнира."
                )
        return errors

    def clean(self) -> None:
        """Проверить календарь, продолжительность и географию турнира.

        Неизменённые ошибочные даты старых записей не блокируют правки других
        настроек. Изменение дат или продолжительности требует корректного
        календаря; существующие значения не исправляются молча.

        Raises:
            ValidationError: Если новые даты или регион противоречат настройкам.
        """
        super().clean()
        self.is_one_day = self.duration == TournamentDuration.SINGLE_DAY
        errors = self.get_calendar_errors()
        if errors and self.pk and not self._state.adding:
            previous = (
                type(self)
                .objects.using(self._state.db)
                .filter(pk=self.pk)
                .values(
                    "start_date",
                    "start_time",
                    "end_date",
                    "duration",
                    "registration_deadline",
                )
                .first()
            )
            if previous is not None:
                dependencies = {
                    "end_date": ("start_date", "end_date", "duration"),
                    "registration_deadline": (
                        "start_date",
                        "start_time",
                        "registration_deadline",
                    ),
                }
                for field, calendar_fields in dependencies.items():
                    if field in errors and all(
                        getattr(self, related) == previous[related]
                        for related in calendar_fields
                    ):
                        errors.pop(field)
        if self.end_date is None:
            self.end_date = self.get_event_end_date()
        if (self.city or "").strip() and not city_uses_moscow_geo(self.city):
            self.region = ""
            self.geo_area = None
        elif self.geo_area_id and self.region:
            if self.geo_area.region != self.region:
                errors["geo_area"] = (
                    f"«{self.geo_area.name}» относится к региону "
                    f"«{self.geo_area.get_region_display()}», "
                    "а у турнира указан другой регион."
                )
        if errors:
            raise ValidationError(errors)

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        """Согласовать продолжительность и оплату, сохранив старые интеграции."""
        update_fields = kwargs.get("update_fields")
        fields = set(update_fields) if update_fields is not None else None
        if fields is not None and not fields:
            return

        if self.sport == Sport.PADEL and self.variant != TournamentVariant.DOUBLES:
            self.variant = TournamentVariant.DOUBLES
            if fields is not None:
                fields.add("variant")

        old_status: str | None = None
        previous: dict[str, Any] | None = None
        if self.pk:
            previous = (
                type(self)
                .objects.filter(pk=self.pk)
                .values(
                    "postpayment_deadline_hours",
                    "status",
                    "duration",
                    "is_one_day",
                    "entry_fee",
                    "start_date",
                    "start_time",
                    "end_date",
                )
                .first()
            )
            if previous is not None:
                old_status = previous["status"]

        if fields is None or fields & {"duration", "is_one_day"}:
            legacy_flag_changed = (
                fields is not None
                and "is_one_day" in fields
                and "duration" not in fields
            ) or (
                fields is None
                and previous is not None
                and self.duration == previous["duration"]
                and self.is_one_day != previous["is_one_day"]
            )
            legacy_one_day = (
                fields is None
                and previous is not None
                and self.duration
                == previous["duration"]
                == TournamentDuration.MULTI_DAY
                and self.is_one_day == previous["is_one_day"] is True
            )
            if legacy_flag_changed or legacy_one_day:
                if self.is_one_day:
                    self.duration = TournamentDuration.SINGLE_DAY
                elif self.duration == TournamentDuration.SINGLE_DAY:
                    self.duration = TournamentDuration.MULTI_DAY
            self.is_one_day = self.duration == TournamentDuration.SINGLE_DAY
            if fields is not None:
                fields.update({"duration", "is_one_day"})

        # Не сохраняем случайные несохранённые настройки при частичном update.
        if fields is None or fields & {
            "duration",
            "is_one_day",
            "entry_fee",
            "allow_postpayment",
        }:
            entry_fee = self.entry_fee
            if fields is not None and previous is not None:
                if "entry_fee" not in fields:
                    entry_fee = previous["entry_fee"]
            if (entry_fee or 0) <= 0:
                self.allow_postpayment = False
                if fields is not None:
                    fields.add("allow_postpayment")

        if fields is None or fields & {
            "start_date",
            "end_date",
            "duration",
            "is_one_day",
        }:
            start, end, duration = self.start_date, self.end_date, self.duration
            if fields is not None and previous is not None:
                if "start_date" not in fields:
                    start = previous["start_date"]
                if "end_date" not in fields:
                    end = previous["end_date"]
                if "duration" not in fields:
                    duration = previous["duration"]
            if end is None:
                end_date = self._event_end_date(start, end, duration)
                if end_date is not None:
                    self.end_date = end_date
                    if fields is not None:
                        fields.add("end_date")
        # Если дедлайн регистрации перенесли вперёд после отправки уведомления,
        # сбрасываем отметку, чтобы при следующей проверке уведомление могло уйти снова.
        if self.registration_deadline and self.insufficient_participants_notified_at:
            if self.registration_deadline > timezone.now():
                self.insufficient_participants_notified_at = None
                if fields is not None:
                    fields.add("insufficient_participants_notified_at")
        if self.postpayment_preopen_notified_at and (
            fields is None
            or fields
            & {
                "start_date",
                "start_time",
                "registration_deadline",
                "postpayment_deadline_hours",
                "allow_postpayment",
            }
        ):
            planned_open = self.get_planned_postpayment_open_at()
            if planned_open is None or planned_open > timezone.now() + timedelta(
                hours=2
            ):
                self.postpayment_preopen_notified_at = None
                if fields is not None:
                    fields.add("postpayment_preopen_notified_at")
        # Частичное сохранение не должно тянуть за собой географию: вызывающий
        # перечислил поля осознанно, а запрос к справочнику здесь был бы лишним.
        if fields is None:
            self.resolve_geography()
        else:
            kwargs["update_fields"] = fields
        super().save(*args, **kwargs)

        # Учитываем только сохранённые поля; синхронизация перечитает их из БД.
        if previous is not None:
            changed_deadline_fields = {
                field
                for field in (
                    "postpayment_deadline_hours",
                    "duration",
                    "start_date",
                    "start_time",
                )
                if (fields is None or field in fields)
                and getattr(self, field) != previous[field]
            }
            saved_duration = (
                self.duration
                if fields is None or "duration" in fields
                else previous["duration"]
            )
            single_day_calendar_changed = TournamentDuration.SINGLE_DAY in (
                previous["duration"],
                saved_duration,
            ) and bool(
                changed_deadline_fields & {"duration", "start_date", "start_time"}
            )
            if (
                "postpayment_deadline_hours" in changed_deadline_fields
                or single_day_calendar_changed
            ):
                from .postpayment import sync_postpayment_invoices_deadline

                sync_postpayment_invoices_deadline(self)

        # Отменён → снова активный: сбросить «фантомные» покрытия FT и списать заново.
        # В ретроактивном режиме FT не списываются и возвраты не откатываются.
        if (
            old_status == TournamentStatus.CANCELLED
            and self.status != TournamentStatus.CANCELLED
            and not self.is_retroactive
            and (fields is None or "status" in fields)
        ):
            from .cancel import restore_tournament_after_cancellation

            restore_tournament_after_cancellation(self)


class TournamentPhoto(CompressImageFieldsMixin, models.Model):
    """Фото с турнира для галереи (количество не ограничено, с подписью)."""

    PARTICIPANT_PHOTO_LIMIT = 3

    tournament = models.ForeignKey(
        Tournament,
        on_delete=models.CASCADE,
        related_name="photos",
        verbose_name="Турнир",
    )
    image = models.ImageField(
        "Фото",
        upload_to="tournaments/gallery/",
        validators=[validate_image_max_2mb],
    )
    caption = models.CharField("Подпись", max_length=200, blank=True)
    is_winner_photo = models.BooleanField(
        "На фото победители",
        default=False,
        help_text="При просмотре такого фото в галерее звучит победная музыка.",
    )
    order = models.PositiveSmallIntegerField(
        "Порядок",
        default=0,
        help_text="Не влияет на отображение: в галерее сначала новые фото.",
    )
    uploaded_by = models.ForeignKey(
        "users.Player",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tournament_photos",
        verbose_name="Загрузил",
    )
    created_at = models.DateTimeField("Создано", auto_now_add=True)

    class Meta:
        verbose_name = "Фото турнира"
        verbose_name_plural = "Фото турниров"
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"Фото турнира {self.tournament.name}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Сохранить фото турнира с автоопределением победного снимка по подписи."""
        if (
            self._state.adding
            and not self.is_winner_photo
            and caption_indicates_winner(self.caption)
        ):
            self.is_winner_photo = True
        super().save(*args, **kwargs)


class TournamentPhotoPromptDismissal(models.Model):
    """Отказ участника от напоминания загрузить фото в галерею турнира."""

    tournament = models.ForeignKey(
        Tournament,
        on_delete=models.CASCADE,
        related_name="photo_prompt_dismissals",
        verbose_name="Турнир",
    )
    player = models.ForeignKey(
        "users.Player",
        on_delete=models.CASCADE,
        related_name="tournament_photo_prompt_dismissals",
        verbose_name="Игрок",
    )
    created_at = models.DateTimeField("Создано", auto_now_add=True)

    class Meta:
        verbose_name = "Отказ от напоминания о фото"
        verbose_name_plural = "Отказы от напоминания о фото"
        constraints = [
            models.UniqueConstraint(
                fields=["tournament", "player"],
                name="uniq_tournament_photo_prompt_dismissal",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.player} — не напоминать фото в {self.tournament}"


class TournamentEntryPayment(models.Model):
    """Факт оплаты вступительного взноса пользователем за турнир (для проверки при добавлении админом)."""

    tournament = models.ForeignKey(
        Tournament,
        on_delete=models.CASCADE,
        related_name="entry_payments",
        verbose_name="Турнир",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="tournament_entry_payments",
        verbose_name="Пользователь",
    )
    paid_at = models.DateTimeField("Дата оплаты", auto_now_add=True)

    class Meta:
        verbose_name = "Оплата взноса за турнир"
        verbose_name_plural = "Оплаты взносов за турниры"
        unique_together = [("tournament", "user")]

    def __str__(self) -> str:
        return f"{self.tournament.name} — {self.user}"


class TournamentOnsitePayment(models.Model):
    """Ожидаемый взнос на корте и отдельная, сохраняемая отметка получения денег."""

    if TYPE_CHECKING:
        id: int
        tournament_id: int
        user_id: int
        received_by_id: int | None
        refund_request: TournamentEntryRefundRequest
        get_status_display: Callable[[], str]

    class Status(models.TextChoices):
        """Состояние договорённости об оплате на площадке."""

        EXPECTED = "expected", "Ожидается на корте"
        RECEIVED = "received", "Получено на корте"
        CANCELLED = "cancelled", "Ожидание отменено"
        REPLACED = "replaced", "Оплачено онлайн"

    tournament: models.ForeignKey[Tournament, Tournament] = models.ForeignKey(
        Tournament,
        on_delete=models.PROTECT,
        related_name="onsite_payments",
        verbose_name="Турнир",
    )
    user: models.ForeignKey[User, User] = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="tournament_onsite_payments",
        verbose_name="Участник",
    )
    amount: models.DecimalField[Decimal, Decimal] = models.DecimalField(
        "Сумма (руб)", max_digits=10, decimal_places=2
    )
    status: models.CharField[str, str] = models.CharField(
        "Статус", max_length=16, choices=Status.choices, default=Status.EXPECTED
    )
    created_at: models.DateTimeField[datetime, datetime] = models.DateTimeField(
        "Выбрано", auto_now_add=True
    )
    received_at: models.DateTimeField[datetime | None, datetime | None] = (
        models.DateTimeField("Получено", null=True, blank=True)
    )
    received_by: models.ForeignKey[User | None, User | None] = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="confirmed_tournament_onsite_payments",
        verbose_name="Кто подтвердил получение",
    )
    closed_at: models.DateTimeField[datetime | None, datetime | None] = (
        models.DateTimeField("Ожидание закрыто", null=True, blank=True)
    )
    closed_reason: models.CharField[str, str] = models.CharField(
        "Причина закрытия", max_length=32, blank=True
    )

    class Meta:
        verbose_name = "Оплата турнира на корте"
        verbose_name_plural = "Оплаты турниров на корте"
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["tournament", "user"],
                condition=models.Q(status__in=["expected", "received"]),
                name="uniq_active_tournament_onsite_payment",
            ),
            models.CheckConstraint(
                condition=models.Q(amount__gte=0),
                name="tournament_onsite_amount_nonnegative",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(status="received", received_at__isnull=False)
                    | (
                        ~models.Q(status="received")
                        & models.Q(received_at__isnull=True)
                    )
                ),
                name="tournament_onsite_receipt_timestamp",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.tournament.name} — {self.user}: {self.get_status_display()}"


class TournamentEntryRefundRequest(models.Model):
    """
    Заявка на возврат взноса: участник удалён админом, взнос был оплачен.
    Идентификатор refund_ref подставляется в форму обратной связи для админа.
    """

    tournament = models.ForeignKey(
        Tournament,
        on_delete=models.CASCADE,
        related_name="entry_refund_requests",
        verbose_name="Турнир",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="tournament_entry_refund_requests",
        verbose_name="Пользователь",
    )
    removed_at = models.DateTimeField("Дата удаления", auto_now_add=True)
    amount = models.DecimalField(
        "Сумма к возврату (руб)",
        max_digits=10,
        decimal_places=2,
        default=0,
    )
    refund_ref = models.CharField(
        "Идентификатор заявки (для админа)",
        max_length=32,
        unique=True,
        db_index=True,
    )
    onsite_payment: models.OneToOneField[
        TournamentOnsitePayment | None, TournamentOnsitePayment | None
    ] = models.OneToOneField(
        TournamentOnsitePayment,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="refund_request",
        verbose_name="Полученная оплата на корте",
        help_text="Заявка на ручной возврат не меняет историю получения денег.",
    )

    class Meta:
        verbose_name = "Заявка на возврат взноса"
        verbose_name_plural = "Заявки на возврат взносов"
        ordering = ["-removed_at"]

    def __str__(self) -> str:
        return f"{self.refund_ref}: {self.tournament.name} — {self.user}"


class TournamentRegistrationCoverage(models.Model):
    """Источник покрытия регистрации игрока в турнире.

    Args:
        models.Model: Базовый класс ORM.

    Returns:
        None: Экземпляр используется ORM.
    """

    if TYPE_CHECKING:
        user_id: int
        get_coverage_type_display: Callable[[], str]

    class CoverageType(models.TextChoices):
        """Тип покрытия регистрации.

        Args:
            models.TextChoices: Базовый класс перечислений Django.

        Returns:
            None: Константы используются в полях модели.
        """

        SUBSCRIPTION_SLOT = "subscription_slot", "Слот подписки"
        CLUB_PLAN_SLOT = "club_plan_slot", "Слот клубного тарифа"
        ADMIN_GRANTED = "admin_granted", "Выдано администратором"

    tournament = models.ForeignKey(
        Tournament,
        on_delete=models.CASCADE,
        related_name="registration_coverages",
        verbose_name="Турнир",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="tournament_registration_coverages",
        verbose_name="Пользователь",
    )
    coverage_type = models.CharField(
        "Тип покрытия",
        max_length=32,
        choices=CoverageType.choices,
    )
    created_at = models.DateTimeField("Создано", auto_now_add=True)

    class Meta:
        verbose_name = "Покрытие регистрации турнира"
        verbose_name_plural = "Покрытия регистрации турниров"
        unique_together = [("tournament", "user")]

    def __str__(self) -> str:
        return f"{self.tournament} — {self.user} ({self.get_coverage_type_display()})"


class TournamentWithdrawal(models.Model):
    """Снятие участника/команды после старта кругового турнира.

    Игрок остаётся в списке участников; несыгранные матчи закрываются
    тех. победой соперникам. Запись нужна для идемпотентности, UI и
    исключения из сезонных очков за место.

    Args:
        models.Model: Базовый класс ORM.

    Returns:
        None: Экземпляр используется ORM.
    """

    tournament = models.ForeignKey(
        Tournament,
        on_delete=models.CASCADE,
        related_name="withdrawals",
        verbose_name="Турнир",
    )
    player = models.ForeignKey(
        "users.Player",
        on_delete=models.CASCADE,
        related_name="tournament_withdrawals",
        verbose_name="Игрок",
        null=True,
        blank=True,
    )
    team = models.ForeignKey(
        "TournamentTeam",
        on_delete=models.CASCADE,
        related_name="tournament_withdrawals",
        verbose_name="Команда",
        null=True,
        blank=True,
    )
    withdrawn_at = models.DateTimeField("Снят", auto_now_add=True)
    withdrawn_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tournament_withdrawals_made",
        verbose_name="Кто снял",
    )
    fancoin_refunded = models.BooleanField(
        "FT возвращены",
        default=False,
        help_text="True, если при снятии был возврат FT (не было сыгранных матчей).",
    )

    class Meta:
        verbose_name = "Снятие с турнира"
        verbose_name_plural = "Снятия с турниров"
        constraints = [
            models.UniqueConstraint(
                fields=["tournament", "player"],
                condition=models.Q(player__isnull=False),
                name="uniq_tournament_withdrawal_player",
            ),
            models.UniqueConstraint(
                fields=["tournament", "team"],
                condition=models.Q(team__isnull=False),
                name="uniq_tournament_withdrawal_team",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(player__isnull=False, team__isnull=True)
                    | models.Q(player__isnull=True, team__isnull=False)
                ),
                name="tournament_withdrawal_player_xor_team",
            ),
        ]

    def __str__(self) -> str:
        entity = self.team or self.player
        return f"{self.tournament} — снят {entity}"


class TournamentPostpaymentInvoice(models.Model):
    """Инвойс постоплаты для игрока, зарегистрированного без оплаты.

    Args:
        models.Model: Базовый класс ORM.

    Returns:
        None: Экземпляр используется ORM.
    """

    if TYPE_CHECKING:
        id: int
        tournament_id: int
        user_id: int

    class Status(models.TextChoices):
        """Статусы постоплатного инвойса.

        Args:
            models.TextChoices: Базовый класс перечислений Django.

        Returns:
            None: Константы используются в поле status.
        """

        PENDING = "pending", "Ожидает оплаты"
        PAID = "paid", "Оплачен"
        EXPIRED = "expired", "Просрочен"
        CANCELLED = "cancelled", "Отменён"

    tournament = models.ForeignKey(
        Tournament,
        on_delete=models.CASCADE,
        related_name="postpayment_invoices",
        verbose_name="Турнир",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="tournament_postpayment_invoices",
        verbose_name="Пользователь",
    )
    amount = models.DecimalField(
        "Сумма (руб)", max_digits=10, decimal_places=2, default=0
    )
    due_at = models.DateTimeField("Оплатить до")
    created_at = models.DateTimeField("Создано", auto_now_add=True)
    paid_at = models.DateTimeField("Оплачено", null=True, blank=True)
    reminder_1h_sent_at = models.DateTimeField(
        "Отправлено напоминание за 1 час",
        null=True,
        blank=True,
    )
    payment_link_resent_at = models.DateTimeField(
        "Повторная отправка ссылки",
        null=True,
        blank=True,
        help_text="Время последней ручной повторной отправки ссылки на оплату.",
    )
    status = models.CharField(
        "Статус",
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
    )
    yookassa_payment_id = models.CharField(
        "ID платежа YooKassa",
        max_length=64,
        blank=True,
    )

    class Meta:
        verbose_name = "Инвойс постоплаты турнира"
        verbose_name_plural = "Инвойсы постоплаты турниров"
        unique_together = [("tournament", "user")]

    def __str__(self) -> str:
        return f"{self.tournament} — {self.user} ({self.get_status_display()})"


class TournamentPostpaymentCallLog(models.Model):
    """Отметка о звонке администратора участнику по постоплате.

    Args:
        models.Model: Базовый класс ORM.

    Returns:
        None: Экземпляр используется ORM.
    """

    tournament = models.ForeignKey(
        Tournament,
        on_delete=models.CASCADE,
        related_name="postpayment_call_logs",
        verbose_name="Турнир",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="tournament_postpayment_call_logs",
        verbose_name="Участник",
    )
    called_at = models.DateTimeField("Время звонка", default=timezone.now)
    called_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tournament_postpayment_calls_made",
        verbose_name="Кто звонил",
    )

    class Meta:
        verbose_name = "Звонок по постоплате"
        verbose_name_plural = "Звонки по постоплате"
        unique_together = [("tournament", "user")]

    def __str__(self) -> str:
        return f"{self.tournament} — {self.user} ({self.called_at})"


class TVDTournament(Tournament):
    """Прокси-модель для раздела турниров «Группы + плей-офф» в админке."""

    class Meta:
        proxy = True
        verbose_name = "Турнир «Группы + плей-офф»"
        verbose_name_plural = "Турниры «Группы + плей-офф»"


class TournamentTeam(models.Model):
    """Команда (пара) в парном турнире. player2=null — ожидает партнёра."""

    if TYPE_CHECKING:
        id: int
        player1_id: int
        player2_id: int | None

    tournament = models.ForeignKey(
        Tournament,
        on_delete=models.CASCADE,
        related_name="teams",
        verbose_name="Турнир",
    )
    player1 = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="doubles_teams_as_player1",
        verbose_name="Игрок 1",
    )
    player2 = models.ForeignKey(
        Player,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="doubles_teams_as_player2",
        verbose_name="Игрок 2 (партнёр)",
    )
    created_at = models.DateTimeField("Создано", auto_now_add=True)

    class Meta:
        verbose_name = "Команда турнира"
        verbose_name_plural = "Команды турниров"
        unique_together = (("tournament", "player1"),)
        ordering = ["created_at"]

    def __str__(self) -> str:
        if self.player2:
            return f"{self.player1} / {self.player2}"
        return f"{self.player1} (ожидает партнёра)"

    def get_display_name(self) -> str:
        """Возвращает отображаемое имя команды (Имя Фамилия / Имя Фамилия)."""
        if self.player2:
            return (
                f"{self.player1.get_display_name()} / {self.player2.get_display_name()}"
            )
        return f"{self.player1.get_display_name()} (ожидает партнёра)"

    def is_complete(self) -> bool:
        """Команда полная (оба игрока указаны)."""
        return self.player2_id is not None


class TVDGroup(models.Model):
    """Группа турнира формата «Группы + плей-офф»."""

    if TYPE_CHECKING:
        members: RelatedManager[TVDGroupMember]
        matches: RelatedManager[Match]

    tournament = models.ForeignKey(
        Tournament,
        on_delete=models.CASCADE,
        related_name="tvd_groups",
        verbose_name="Турнир",
    )
    name = models.CharField("Название группы", max_length=10)  # A, B, C, ...
    order = models.PositiveSmallIntegerField("Порядок", default=0)
    is_completed = models.BooleanField("Группа завершена", default=False)

    class Meta:
        verbose_name = "Группа турнира «Группы + плей-офф»"
        verbose_name_plural = "Группы турниров «Группы + плей-офф»"
        unique_together = [("tournament", "name")]
        ordering = ["tournament", "order", "name"]

    def __str__(self) -> str:
        return f"{self.tournament.name} — Группа {self.name}"


class TVDGroupMember(models.Model):
    """
    Участник группы турнира формата «Группы + плей-офф».
    Одиночный: group + player (team=null). Парный: group + team (player=null, для совместимости можно player=team.player1).
    """

    if TYPE_CHECKING:
        player_id: int | None
        team_id: int | None

    group = models.ForeignKey(
        TVDGroup,
        on_delete=models.CASCADE,
        related_name="members",
        verbose_name="Группа",
    )
    player = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="tvd_group_memberships",
        verbose_name="Игрок",
        null=True,
        blank=True,
        help_text="Для одиночного турнира. Для парного — используйте team.",
    )
    team = models.ForeignKey(
        "TournamentTeam",
        on_delete=models.CASCADE,
        related_name="tvd_group_memberships",
        verbose_name="Команда",
        null=True,
        blank=True,
        help_text="Для парного турнира. Для одиночного — используйте player.",
    )
    seed = models.PositiveSmallIntegerField(
        "Посев",
        null=True,
        blank=True,
        help_text="Номер посева (1 = сильнейший в группе).",
    )
    wins = models.PositiveIntegerField("Победы", default=0)
    losses = models.PositiveIntegerField("Поражения", default=0)
    games_won = models.PositiveIntegerField("Геймов выиграно", default=0)
    games_lost = models.PositiveIntegerField("Геймов проиграно", default=0)
    final_place = models.PositiveSmallIntegerField(
        "Место в группе",
        null=True,
        blank=True,
        help_text="1, 2, 3 (или 4 для групп по 4 человека).",
    )

    class Meta:
        verbose_name = "Участник группы"
        verbose_name_plural = "Участники групп"
        ordering = ["group", "final_place", "seed"]
        constraints = [
            models.UniqueConstraint(
                fields=["group", "player"],
                condition=models.Q(player__isnull=False),
                name="tvdgroupmember_unique_group_player",
            ),
            models.UniqueConstraint(
                fields=["group", "team"],
                condition=models.Q(team__isnull=False),
                name="tvdgroupmember_unique_group_team",
            ),
        ]

    def __str__(self) -> str:
        if self.team_id:
            return f"{self.team} в {self.group}"
        return f"{self.player} в {self.group}"

    def get_entity_display(self):
        """Игрок или команда для отображения."""
        if self.team_id:
            return str(self.team)
        return str(self.player) if self.player_id else "—"


class Match(models.Model):
    """Матч между двумя игроками или командами."""

    if TYPE_CHECKING:
        id: int
        player1_id: int | None
        player2_id: int | None
        partner1_id: int | None
        partner2_id: int | None
        team1_id: int | None
        team2_id: int | None
        winner_id: int | None
        winner_team_id: int | None

    # Служебные атрибуты сигналов: только типы, без полей БД и runtime-значений.
    _no_show_penalty_side1: float
    _no_show_penalty_side2: float
    _no_show_penalty: float
    _force_wo_recalc: bool

    _result_changed: bool
    _old_match_snapshot: dict[str, Any] | None
    _old_status: str | None

    class MatchStatus(models.TextChoices):
        PENDING = "pending", "Ожидает участников"
        SCHEDULED = "scheduled", "Запланирован"
        IN_PROGRESS = "in_progress", "В процессе"
        COMPLETED = "completed", "Завершён"
        CANCELLED = "cancelled", "Отменён"
        WALKOVER = "walkover", "Без игры"

    class ResultChoice(models.TextChoices):
        WIN = "win", "Победа"
        DRAW = "draw", "Ничья"
        LOSS = "loss", "Поражение"
        WALKOVER_WIN = "walkover_win", "Тех. победа"
        WALKOVER_LOSS = "walkover_loss", "Тех. поражение"

    class ProposalStatus(models.TextChoices):
        PENDING = "pending", "Ожидает подтверждения"
        ACCEPTED = "accepted", "Подтверждено"
        REJECTED = "rejected", "Отклонено"

    class MatchType(models.TextChoices):
        TOURNAMENT = "tournament", "Турнирный матч"
        SPARRING = "sparring", "Спарринг (личная встреча)"

    tournament = models.ForeignKey(
        Tournament,
        on_delete=models.CASCADE,
        related_name="matches",
        verbose_name="Турнир",
        null=True,
        blank=True,
        help_text="Для турнирных матчей. Для спаррингов оставить пустым.",
    )
    match_type = models.CharField(
        "Тип матча",
        max_length=20,
        choices=MatchType.choices,
        default=MatchType.TOURNAMENT,
        help_text="Турнирный матч или спарринг (личная встреча)",
    )
    sport = models.CharField(
        "Вид спорта",
        max_length=20,
        choices=Sport.choices,
        default=Sport.TENNIS,
        db_index=True,
        help_text="Для турнирного матча совпадает с турниром. От него зависит, какой рейтинг обновлять.",
    )
    sparring_response = models.OneToOneField(
        "sparring.SparringResponse",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="match",
        verbose_name="Отклик на спарринг",
        help_text="Связь с откликом на спарринг, если матч создан из спарринга",
    )
    sparring_team_request = models.ForeignKey(
        "sparring.DoublesMatchRequest",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="series_matches",
        verbose_name="Командная серия спарринга",
        help_text=(
            "Для командного спарринга хранит исходную заявку, к которой относится "
            "матч из серии."
        ),
    )
    court = models.ForeignKey(
        "courts.Court",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="matches",
        verbose_name="Корт",
    )
    round_name = models.CharField("Раунд", max_length=50, blank=True)
    round_index = models.PositiveSmallIntegerField(
        "Индекс раунда (1=1 круг, 2=2 круг, …)",
        default=1,
        help_text="Для сортировки и начисления сезонных очков.",
    )
    round_order = models.PositiveSmallIntegerField(
        "Порядок матча в раунде",
        default=1,
        help_text="Номер пары в раунде (1–8 для 16 участников в R1).",
    )
    is_consolation = models.BooleanField(
        "Подвал (матч вылетевших)",
        default=False,
    )
    manual_stage = models.ForeignKey(
        "ManualTournamentStage",
        on_delete=models.RESTRICT,
        null=True,
        blank=True,
        related_name="matches",
        verbose_name="Ручной этап",
    )
    tvd_group = models.ForeignKey(
        TVDGroup,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="matches",
        verbose_name="Группа турнира",
        help_text="Для матчей группового этапа.",
    )
    tvd_stage = models.CharField(
        "Этап группового турнира",
        max_length=30,
        blank=True,
        help_text="group, main_qf, main_sf, main_final, third_place, consolation_sf, consolation_final",
    )
    deadline = models.DateTimeField(
        "Дедлайн матча",
        null=True,
        blank=True,
        help_text="До этой даты матч должен быть сыгран (одноэтапная сетка).",
    )
    deadline_overdue_notified_at = models.DateTimeField(
        "Админы уведомлены о просрочке",
        null=True,
        blank=True,
        help_text=(
            "Когда администраторам отправили уведомление о просроченном дедлайне. "
            "Сбрасывается при продлении дедлайна."
        ),
    )
    walkover_no_show_side1 = models.BooleanField(
        "Неявка стороны 1",
        default=False,
        help_text="Walkover (неявка) игроку 1 / команде 1.",
    )
    walkover_no_show_side2 = models.BooleanField(
        "Неявка стороны 2",
        default=False,
        help_text="Walkover (неявка) игроку 2 / команде 2.",
    )
    next_match = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="prev_matches",
        verbose_name="Следующий матч (победитель)",
    )
    loser_next_match = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="prev_matches_loser",
        verbose_name="Следующий матч (проигравший)",
        help_text="Для олимпийской системы: матч за следующее место (утешительная сетка).",
    )
    placement_min = models.PositiveSmallIntegerField(
        "Минимальное место (диапазон)",
        null=True,
        blank=True,
        help_text="Олимпийская система: за какое место идёт борьба (напр. 5 для сетки 5–8).",
    )
    placement_max = models.PositiveSmallIntegerField(
        "Максимальное место (диапазон)",
        null=True,
        blank=True,
        help_text="Олимпийская система: верхняя граница места (напр. 8).",
    )

    player1 = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="matches_as_player1",
        verbose_name="Игрок 1",
        null=True,
        blank=True,
        help_text="Для одиночных: игрок 1. Для парных: первый игрок команды 1 (player1 из team1).",
    )
    player2 = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="matches_as_player2",
        verbose_name="Игрок 2",
        null=True,
        blank=True,
        help_text="Для одиночных: игрок 2. Для парных: первый игрок команды 2 (player1 из team2).",
    )
    partner1 = models.ForeignKey(
        Player,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="matches_as_partner1",
        verbose_name="Партнёр стороны 1",
        help_text="Для парного спарринга: второй игрок команды 1.",
    )
    partner2 = models.ForeignKey(
        Player,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="matches_as_partner2",
        verbose_name="Партнёр стороны 2",
        help_text="Для парного спарринга: второй игрок команды 2.",
    )
    team1 = models.ForeignKey(
        TournamentTeam,
        on_delete=models.CASCADE,
        related_name="matches_as_team1",
        verbose_name="Команда 1",
        null=True,
        blank=True,
    )
    team2 = models.ForeignKey(
        TournamentTeam,
        on_delete=models.CASCADE,
        related_name="matches_as_team2",
        verbose_name="Команда 2",
        null=True,
        blank=True,
    )
    winner = models.ForeignKey(
        Player,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="matches_won_rel",
        verbose_name="Победитель",
        help_text="Для парных: один из игроков победившей команды.",
    )
    winner_team = models.ForeignKey(
        TournamentTeam,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="matches_won",
        verbose_name="Победившая команда",
    )

    # Score as sets
    player1_set1 = models.PositiveSmallIntegerField("П1 Сет 1", null=True, blank=True)
    player2_set1 = models.PositiveSmallIntegerField("П2 Сет 1", null=True, blank=True)
    player1_set2 = models.PositiveSmallIntegerField("П1 Сет 2", null=True, blank=True)
    player2_set2 = models.PositiveSmallIntegerField("П2 Сет 2", null=True, blank=True)
    player1_set3 = models.PositiveSmallIntegerField("П1 Сет 3", null=True, blank=True)
    player2_set3 = models.PositiveSmallIntegerField("П2 Сет 3", null=True, blank=True)
    is_nonstandard_score = models.BooleanField(
        "Нестандартный счёт",
        default=False,
        help_text=(
            "Матч остановлен по времени, счёт не доигран, "
            "победитель определён по договорённости сторон."
        ),
    )

    scheduled_datetime = models.DateTimeField("Дата и время", null=True, blank=True)
    completed_datetime = models.DateTimeField("Завершён", null=True, blank=True)
    status = models.CharField(
        "Статус",
        max_length=20,
        choices=MatchStatus.choices,
        default=MatchStatus.SCHEDULED,
    )

    points_player1 = models.IntegerField("Очки П1", default=0)
    points_player2 = models.IntegerField("Очки П2", default=0)

    # FAN rating tracking
    class RatingCalcStatus(models.TextChoices):
        NOT_APPLICABLE = "na", "Не применимо"
        PENDING = "pending_calc", "Ожидает расчёта"
        CALCULATED = "calculated", "Рассчитано"

    rating_status = models.CharField(
        "Статус рейтинга",
        max_length=20,
        choices=RatingCalcStatus.choices,
        default=RatingCalcStatus.NOT_APPLICABLE,
        db_index=True,
        help_text="pending_calc — матч ждёт ежемесячного пересчёта; calculated — рейтинг обновлён.",
    )
    rating_delta_player1 = models.FloatField(
        "Изменение рейтинга П1",
        default=0.0,
        help_text="Дельта рейтинга для игрока 1 / команды 1 после расчёта.",
    )
    rating_delta_player2 = models.FloatField(
        "Изменение рейтинга П2",
        default=0.0,
        help_text="Дельта рейтинга для игрока 2 / команды 2 после расчёта.",
    )

    created_at = models.DateTimeField("Создан", auto_now_add=True)

    class Meta:
        verbose_name = "Матч"
        verbose_name_plural = "Матчи"
        ordering = ["-scheduled_datetime"]

    @transaction.atomic
    def save(self, *args: Any, **kwargs: Any) -> None:
        """Сохранить матч и его эффекты под общими блокировками до запуска сигналов."""
        from django.core.exceptions import ValidationError

        from apps.sparring.models import DoublesMatchRequest

        from .manual_stages import result_is_locked
        from .match_locking import lock_match, lock_match_participants

        if self.manual_stage_id:
            if self.manual_stage.tournament_id != self.tournament_id:
                raise ValidationError("Этап не принадлежит этому турниру.")
            # Один турнир сериализует результаты и переход между этапами.
            locked_tournament = Tournament.objects.select_for_update().get(
                pk=self.tournament_id
            )
            previous = Match.objects.filter(pk=self.pk).first() if self.pk else None
            result_fields = (
                "status",
                "winner_id",
                "winner_team_id",
                "player1_id",
                "player2_id",
                "team1_id",
                "team2_id",
                "walkover_no_show_side1",
                "walkover_no_show_side2",
                "player1_set1",
                "player2_set1",
                "player1_set2",
                "player2_set2",
                "player1_set3",
                "player2_set3",
                "is_nonstandard_score",
            )
            requested = kwargs.get("update_fields")
            changed = previous and any(
                (
                    requested is None
                    or field in requested
                    or field.removesuffix("_id") in requested
                )
                and getattr(previous, field) != getattr(self, field)
                for field in result_fields
            )
            if changed and (
                locked_tournament.status
                in (TournamentStatus.COMPLETED, TournamentStatus.CANCELLED)
                or result_is_locked(previous)
            ):
                raise ValidationError(
                    "Результат зафиксирован следующим этапом или завершением турнира."
                )
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = frozenset(update_fields)
            if not update_fields:
                return
            kwargs["update_fields"] = update_fields
        old = (
            lock_match(self.pk, additional_request_id=self.sparring_team_request_id)
            if self.pk and not self._state.adding
            else None
        )
        if old is None and self.sparring_team_request_id:
            DoublesMatchRequest.objects.select_for_update(no_key=True).get(
                pk=self.sparring_team_request_id
            )
        if old is not None and update_fields is not None:
            # Сигналы должны видеть сохраняемое состояние, а не старую копию
            # полей, которые update_fields вообще не записывает в БД.
            for field in self._meta.concrete_fields:
                if not field.primary_key and not {
                    field.name,
                    field.attname,
                }.intersection(update_fields):
                    setattr(self, field.attname, getattr(old, field.attname))
        if self.tournament_id and update_fields is None:
            tournament_sport = (
                self.tournament.sport
                if getattr(self, "tournament", None) is not None
                and self.tournament.pk == self.tournament_id
                else Tournament.objects.filter(pk=self.tournament_id)
                .values_list("sport", flat=True)
                .first()
            )
            if tournament_sport:
                self.sport = tournament_sport
        completed = self.status in (
            self.MatchStatus.COMPLETED,
            self.MatchStatus.WALKOVER,
        )
        if completed or (
            old is not None
            and old.status in (self.MatchStatus.COMPLETED, self.MatchStatus.WALKOVER)
        ):
            lock_match_participants(self, *([old] if old is not None else []))
        completion_fields = {
            "rating_status",
            "rating_delta_player1",
            "rating_delta_player2",
            "completed_datetime",
        }
        if completed and update_fields is not None:
            kwargs["update_fields"] = update_fields | completion_fields
        super().save(*args, **kwargs)
        if completed:
            self.refresh_from_db(fields=completion_fields)

    def __str__(self) -> str:
        if self.team1 and self.team2:
            return f"{self.team1} vs {self.team2}"
        if self.player1 and self.player2:
            return f"{self.player1} vs {self.player2}"
        return "Матч"

    def is_sparring(self) -> bool:
        """Проверка, является ли матч спаррингом (личной встречей)."""
        return bool(self.match_type == self.MatchType.SPARRING)

    def allows_nonstandard_result(self) -> bool:
        """Разрешён ли нестандартный счёт по договорённости.

        В спаррингах результат всегда определяется участниками. В турнирах
        правило доступно в сетках на выбывание и в групповом этапе, но не в
        круговых и не в однодневных турнирах, где места определяются полным
        форматом матча.
        """
        if self.is_sparring():
            return True
        if not self.is_tournament_match():
            return False
        tournament = self.tournament
        return tournament is not None and tournament.allows_nonstandard_result()

    def is_sparring_draw(self) -> bool:
        """Определить сыгранную ничью по сетам, отличая её от матча без результата."""
        if not self.is_sparring() or self.status != self.MatchStatus.COMPLETED:
            return False
        if self.winner_id or self.winner_team_id:
            return False
        balance = 0
        played = False
        for a, b in (
            (self.player1_set1, self.player2_set1),
            (self.player1_set2, self.player2_set2),
            (self.player1_set3, self.player2_set3),
        ):
            if a is None and b is None:
                continue
            if a is None or b is None:
                return False
            played = played or bool(a or b)
            balance += (a > b) - (b > a)
        return played and balance == 0

    def is_friendly_sparring(self) -> bool:
        """Прочитать свежий дружеский режим заявки, серии или прямого приглашения."""
        if not self.is_sparring():
            return False
        from apps.sparring.models import DoublesMatchRequest, SparringResponse

        if self.sparring_team_request_id:
            return bool(
                DoublesMatchRequest.objects.filter(pk=self.sparring_team_request_id)
                .values_list("is_friendly", flat=True)
                .first()
            )
        if self.sparring_response_id:
            return bool(
                SparringResponse.objects.filter(pk=self.sparring_response_id)
                .values_list("sparring_request__is_friendly", flat=True)
                .first()
            )
        if self.pk is None:
            # У ещё не сохранённого матча обратных связей быть не может,
            # а обращение к ним до INSERT поднимает ValueError.
            return False
        if self.sparring_invitation_records.filter(is_friendly=True).exists():
            return True
        return bool(
            self.doubles_match_request.values_list("is_friendly", flat=True).first()
        )

    def is_doubles_sparring(self) -> bool:
        """Проверка, создан ли матч из заявки на парный спарринг (2×2)."""
        if not self.is_sparring():
            return False
        if self.partner1_id and self.partner2_id:
            return True
        if not self.sparring_response_id:
            return False
        try:
            request = self.sparring_response.sparring_request
            return getattr(request, "match_type", None) == "doubles"
        except Exception:
            return False

    def is_tournament_match(self) -> bool:
        """Проверка, является ли матч турнирным."""
        return (
            self.match_type == self.MatchType.TOURNAMENT
            and self.tournament_id is not None
        )

    def get_player1_display(self) -> str:
        """Отображаемое имя стороны 1 (игрок или команда)."""
        if self.team1:
            return str(self.team1)
        if self.partner1 and self.player1:
            return f"{self.player1} / {self.partner1}"
        return str(self.player1) if self.player1 else "—"

    def get_player2_display(self) -> str:
        """Отображаемое имя стороны 2 (игрок или команда)."""
        if self.team2:
            return str(self.team2)
        if self.partner2 and self.player2:
            return f"{self.player2} / {self.partner2}"
        return str(self.player2) if self.player2 else "—"

    def get_side1_player(self):
        """Игрок стороны 1 для ссылки на профиль (player1 команды или player1)."""
        return self.team1.player1 if self.team1 else self.player1

    def get_side2_player(self):
        """Игрок стороны 2 для ссылки на профиль."""
        return self.team2.player1 if self.team2 else self.player2

    def is_bye_match(self) -> bool:
        """Проверить, что матч — технический проход служебного «Свободный круг».

        Returns:
            bool: True, если хотя бы одна сторона — служебный bye-игрок.
        """
        for player in (
            self.player1,
            self.player2,
            self.partner1,
            self.partner2,
        ):
            if player is not None and getattr(player, "is_bye", False):
                return True
        for team in (self.team1, self.team2):
            if team is not None and getattr(team.player1, "is_bye", False):
                return True
        return False

    @property
    def score_display(self) -> str:
        """Return formatted score string."""
        sets = []
        for i in range(1, 4):
            s1 = getattr(self, f"player1_set{i}")
            s2 = getattr(self, f"player2_set{i}")
            if s1 is not None and s2 is not None:
                sets.append(f"{s1}:{s2}")
        return " ".join(sets) if sets else "—"

    def has_set_scores(self) -> bool:
        """Есть ли хотя бы один сет с заполненным счётом."""
        for i in (1, 2, 3):
            if (
                getattr(self, f"player1_set{i}") is not None
                or getattr(self, f"player2_set{i}") is not None
            ):
                return True
        return False

    def is_deadline_overdue(self) -> bool:
        """Дедлайн истёк, а матч ещё не завершён."""
        if not self.deadline:
            return False
        if self.status in (
            self.MatchStatus.COMPLETED,
            self.MatchStatus.WALKOVER,
            self.MatchStatus.CANCELLED,
        ):
            return False
        return bool(self.deadline <= timezone.now())

    def is_all_zero_score(self) -> bool:
        """Счёт состоит только из нулей (технический RT по дедлайну)."""
        has_set = False
        for i in (1, 2, 3):
            s1 = getattr(self, f"player1_set{i}")
            s2 = getattr(self, f"player2_set{i}")
            if s1 is None and s2 is None:
                continue
            has_set = True
            if int(s1 or 0) != 0 or int(s2 or 0) != 0:
                return False
        return has_set

    def is_deadline_auto_rt(self) -> bool:
        """Автоматический Retired по истечении дедлайна: 0:0, без штрафа рейтинга."""
        return self.status == self.MatchStatus.WALKOVER and self.is_all_zero_score()

    def shows_rt_badge(self) -> bool:
        """Показывать бейдж Rt.: Retired 6:0 или авто-RT по дедлайну."""
        return self.is_walkover_loss() or self.is_deadline_auto_rt()

    def can_reopen_by_deadline(self) -> bool:
        """Матч можно вернуть в игру, сменив дедлайн (авто-RT или клубный WO)."""
        return self.is_deadline_auto_rt() or self.is_no_show_walkover()

    def is_no_show_walkover(self) -> bool:
        """Walkover без счёта: матч не состоялся (неявка), не Retired.

        Снятие участника помечает рейтинг как NOT_APPLICABLE и сюда не входит.
        """
        if self.status != self.MatchStatus.WALKOVER:
            return False
        if self.rating_status == self.RatingCalcStatus.NOT_APPLICABLE:
            return False
        return not self.has_set_scores()

    def get_no_show_sides(self) -> tuple[bool, bool]:
        """Какие стороны отмечены Walkover (неявкой).

        Если флаги ещё не заполнены (старые матчи), выводит стороны из победителя:
        нет победителя — обе стороны, иначе неявка у проигравшего.
        """
        if self.walkover_no_show_side1 or self.walkover_no_show_side2:
            return bool(self.walkover_no_show_side1), bool(self.walkover_no_show_side2)
        if not self.is_no_show_walkover():
            return False, False
        if self.winner_id is None and self.winner_team_id is None:
            return True, True
        if self.team1_id and self.team2_id:
            return (
                self.winner_team_id == self.team2_id,
                self.winner_team_id == self.team1_id,
            )
        return (
            self.winner_id == self.player2_id,
            self.winner_id == self.player1_id,
        )

    def is_mutual_no_show_walkover(self) -> bool:
        """Walkover (неявка) обеим сторонам: нет победителя, оба получают штраф."""
        side1, side2 = self.get_no_show_sides()
        return self.is_no_show_walkover() and side1 and side2

    def displayed_walkover_penalty(self, side: int) -> float:
        """Штраф стороны для формы управления (модуль дельты или 40 по умолчанию)."""
        from .rating import WALKOVER_NO_SHOW_PENALTY

        side1, side2 = self.get_no_show_sides()
        flagged = side1 if side == 1 else side2
        delta = self.rating_delta_player1 if side == 1 else self.rating_delta_player2
        if flagged:
            amount = abs(float(delta or 0.0))
            return amount if amount else float(WALKOVER_NO_SHOW_PENALTY)
        return float(WALKOVER_NO_SHOW_PENALTY)

    @property
    def walkover_penalty_display_side1(self) -> str:
        """Штраф стороны 1 для input value."""
        return f"{self.displayed_walkover_penalty(1):g}"

    @property
    def walkover_penalty_display_side2(self) -> str:
        """Штраф стороны 2 для input value."""
        return f"{self.displayed_walkover_penalty(2):g}"

    @property
    def walkover_side1_checked(self) -> bool:
        """Сторона 1 отмечена неявкой."""
        return self.get_no_show_sides()[0]

    @property
    def walkover_side2_checked(self) -> bool:
        """Сторона 2 отмечена неявкой."""
        return self.get_no_show_sides()[1]

    def is_walkover_loss(self) -> bool:
        """
        Проверка, является ли матч тех.поражением (Retired): матч начался,
        но не был доигран, счёт записан как 6:0 6:0. Проигравший получает
        штраф FAN + 40.

        Неявка (Walkover без счёта) сюда не входит: у неё фиксированный штраф
        и отдельная ветка расчёта рейтинга.
        """
        if self.is_no_show_walkover():
            return False
        # Проверяем через принятые proposals
        if self.result_proposals.filter(
            status=Match.ProposalStatus.ACCEPTED,
            result__in=[
                Match.ResultChoice.WALKOVER_LOSS,
                Match.ResultChoice.WALKOVER_WIN,
            ],
        ).exists():
            return True
        # Альтернативная проверка: статус WALKOVER и счёт 6:0 6:0 или 0:6 0:6
        if self.status == Match.MatchStatus.WALKOVER:
            if (
                self.player1_set1 == 6
                and self.player2_set1 == 0
                and self.player1_set2 == 6
                and self.player2_set2 == 0
            ):
                return True
            if (
                self.player1_set1 == 0
                and self.player2_set1 == 6
                and self.player1_set2 == 0
                and self.player2_set2 == 6
            ):
                return True
        return False


class MatchResultProposal(models.Model):
    """Заявка на результат с отдельной отметкой его однократного применения."""

    _confirmed_by_user: User | None

    match = models.ForeignKey(
        Match,
        on_delete=models.CASCADE,
        related_name="result_proposals",
        verbose_name="Матч",
    )
    proposer = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="proposed_results",
        verbose_name="Инициатор",
    )
    result = models.CharField(
        "Результат",
        max_length=20,
        choices=Match.ResultChoice.choices,
        default=Match.ResultChoice.WIN,
    )
    # Proposed score
    player1_set1 = models.PositiveSmallIntegerField("П1 Сет 1", null=True, blank=True)
    player2_set1 = models.PositiveSmallIntegerField("П2 Сет 1", null=True, blank=True)
    player1_set2 = models.PositiveSmallIntegerField("П1 Сет 2", null=True, blank=True)
    player2_set2 = models.PositiveSmallIntegerField("П2 Сет 2", null=True, blank=True)
    player1_set3 = models.PositiveSmallIntegerField("П1 Сет 3", null=True, blank=True)
    player2_set3 = models.PositiveSmallIntegerField("П2 Сет 3", null=True, blank=True)
    is_nonstandard_score = models.BooleanField(
        "Нестандартный счёт",
        default=False,
        help_text=(
            "Победитель определён по договорённости сторон: "
            "счёт не доигран по правилам тенниса."
        ),
    )

    status = models.CharField(
        "Статус",
        max_length=20,
        choices=Match.ProposalStatus.choices,
        default=Match.ProposalStatus.PENDING,
    )

    created_at = models.DateTimeField("Создано", auto_now_add=True)
    applied_at: models.DateTimeField[datetime | None, datetime | None] = (
        models.DateTimeField(
            "Результат применён", null=True, blank=True, editable=False
        )
    )

    class Meta:
        verbose_name = "Предложенный результат"
        verbose_name_plural = "Предложенные результаты"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return (
            f"{self.match} — {self.get_result_display()} ({self.get_status_display()})"
        )


class SparringDeadlineExtension(models.Model):
    """Однократное продление дедлайна спарринга конкретным участником."""

    match = models.ForeignKey(
        Match,
        on_delete=models.CASCADE,
        related_name="sparring_deadline_extensions",
        verbose_name="Матч",
    )
    player = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        verbose_name="Игрок",
    )
    old_deadline = models.DateTimeField("Прежний дедлайн")
    new_deadline = models.DateTimeField("Новый дедлайн")
    created_at = models.DateTimeField("Продлено", auto_now_add=True)

    class Meta:
        verbose_name = "Продление спарринга"
        verbose_name_plural = "Продления спарринга"
        constraints = [
            models.UniqueConstraint(
                fields=["match", "player"],
                name="unique_sparring_extension_player",
            ),
        ]


class DeadlineExtensionRequest(models.Model):
    """Запрос участника матча на продление дедлайна (кнопка в Telegram-боте)."""

    class Status(models.TextChoices):
        PENDING = "pending", "На рассмотрении"
        APPROVED = "approved", "Одобрено"
        REJECTED = "rejected", "Отклонено"

    match = models.ForeignKey(
        Match,
        on_delete=models.CASCADE,
        related_name="deadline_extension_requests",
        verbose_name="Матч",
    )
    requested_by = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="deadline_extension_requests",
        verbose_name="Кто запросил",
    )
    status = models.CharField(
        "Статус",
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    created_at = models.DateTimeField("Создано", auto_now_add=True)
    processed_at = models.DateTimeField("Обработано", null=True, blank=True)

    class Meta:
        verbose_name = "Запрос продления дедлайна"
        verbose_name_plural = "Запросы продления дедлайна"
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.match} — {self.requested_by} ({self.get_status_display()})"


class HeadToHead(models.Model):
    """Head-to-head statistics between two players."""

    player1 = models.ForeignKey(
        Player, on_delete=models.CASCADE, related_name="h2h_as_player1"
    )
    player2 = models.ForeignKey(
        Player, on_delete=models.CASCADE, related_name="h2h_as_player2"
    )
    player1_wins = models.PositiveIntegerField("Победы П1", default=0)
    player2_wins = models.PositiveIntegerField("Победы П2", default=0)

    class Meta:
        verbose_name = "Личная встреча"
        verbose_name_plural = "Личные встречи"
        unique_together = ("player1", "player2")

    def __str__(self) -> str:
        return f"{self.player1} {self.player1_wins}:{self.player2_wins} {self.player2}"


class SeasonRating(models.Model):
    """Season rating for a player."""

    player = models.ForeignKey(
        Player, on_delete=models.CASCADE, related_name="season_ratings"
    )
    sport = models.CharField(
        "Вид спорта",
        max_length=20,
        choices=Sport.choices,
        default=Sport.TENNIS,
        db_index=True,
    )
    season = models.CharField("Сезон", max_length=20)  # e.g., "2026"
    category = models.CharField("Категория", max_length=20, choices=SkillLevel.choices)
    points = models.IntegerField("Очки", default=0)
    rank = models.PositiveIntegerField("Место", default=0)

    class Meta:
        verbose_name = "Рейтинг сезона"
        verbose_name_plural = "Рейтинги сезонов"
        unique_together = ("player", "season", "category", "sport")
        ordering = ["-points"]

    def __str__(self) -> str:
        return f"{self.player} - {self.season} ({self.points} очков)"


class ManualTournamentStage(models.Model):
    """Этап свободного ручного сценария без изменения формата турнира."""

    class Kind(models.TextChoices):
        ROUND = "custom_round", "Круговой"
        KNOCKOUT = "custom_knockout", "Олимпийский на выбывание"
        PLACES = "custom_places", "Олимпийский за все места"
        CUSTOM_MATCHES = "custom_matches", "Свободные матчи"
        QUALIFIER = "qualifier", "Круговой отбор"
        MAIN = "main", "Основная олимпийская сетка"
        CONSOLATION = "consolation", "Утешительная олимпийская сетка"

    tournament = models.ForeignKey(
        Tournament, on_delete=models.CASCADE, related_name="manual_stages"
    )
    name = models.CharField("Название", max_length=80)
    tour_name = models.CharField("Тур", max_length=80, blank=True, default="")
    kind = models.CharField("Тип этапа", max_length=16, choices=Kind.choices)
    order = models.PositiveSmallIntegerField("Порядок", default=1)
    member_tokens = models.JSONField("Участники в порядке посева", default=list)

    class Meta:
        ordering = ["order", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["tournament", "tour_name", "name"],
                name="unique_manual_grid_in_tour",
            )
        ]

    def __str__(self) -> str:
        return f"{self.tour_name} · {self.name}" if self.tour_name else str(self.name)


class TournamentPlayerResult(models.Model):
    """Результат игрока в турнире (одноэтапная сетка / олимпийская) — раунд вылета или место и начисленные очки."""

    class RoundEliminated(models.TextChoices):
        R1 = "r1", "1 круг"
        R2 = "r2", "2 круг"
        SF = "sf", "Полуфинал"
        FINAL = "final", "Финал"
        WINNER = "winner", "Победитель"

    tournament = models.ForeignKey(
        Tournament, on_delete=models.CASCADE, related_name="fan_results"
    )
    player = models.ForeignKey(
        Player, on_delete=models.CASCADE, related_name="tournament_fan_results"
    )
    round_eliminated = models.CharField(
        "Раунд вылета",
        max_length=10,
        choices=RoundEliminated.choices,
        blank=True,
    )
    place = models.PositiveSmallIntegerField(
        "Итоговое место",
        null=True,
        blank=True,
        help_text="Олимпийская система: занятое место (1, 2, 3, …).",
    )
    fan_points = models.PositiveIntegerField("Начислено сезонных очков", default=0)
    is_consolation = models.BooleanField("Вылет в подвале", default=False)

    if TYPE_CHECKING:
        # Аннотация trophy_results(): место, за которое положен кубок.
        trophy_place: int

    class Meta:
        verbose_name = "Результат в турнире"
        verbose_name_plural = "Результаты в турнирах"
        unique_together = ("tournament", "player")
        ordering = ["-fan_points"]

    def __str__(self) -> str:
        return f"{self.player} — {self.get_round_eliminated_display()} ({self.fan_points} очков)"


class SeasonPoints(models.Model):
    """Сезонные очки игрока за текущий сезон.

    Очки накапливаются в течение сезона (Зима: Октябрь-Апрель, Лето: Май-Сентябрь)
    и сбрасываются в ноль в конце сезона с архивацией результатов.
    """

    player = models.OneToOneField(
        Player,
        on_delete=models.CASCADE,
        related_name="season_points",
        verbose_name="Игрок",
    )
    current_season_points = models.PositiveIntegerField(
        "Очки текущего сезона",
        default=0,
        help_text="Сезонные очки, накопленные в текущем сезоне. Сбрасываются в конце сезона.",
    )
    season_name = models.CharField(
        "Название сезона",
        max_length=20,
        default="",
        help_text="Текущий сезон: 'Зима' или 'Лето'",
    )
    season_year = models.IntegerField(
        "Год сезона",
        default=0,
        help_text="Год текущего сезона",
    )
    updated_at = models.DateTimeField(
        "Обновлено",
        auto_now=True,
        help_text="Время последнего обновления сезонных очков",
    )

    class Meta:
        verbose_name = "Сезонные очки"
        verbose_name_plural = "Сезонные очки"
        ordering = ["-current_season_points"]

    def __str__(self) -> str:
        return f"{self.player}: {self.current_season_points} очков ({self.season_name} {self.season_year})"


class SportSeasonPoints(models.Model):
    """Сезонные очки вида спорта, отличного от тенниса.

    Теннис по-прежнему живёт в ``SeasonPoints`` (один к одному с игроком).
    Падел копится отдельно, чтобы таблица сезона не смешивалась.
    """

    player = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="sport_season_points",
        verbose_name="Игрок",
    )
    sport = models.CharField(
        "Вид спорта",
        max_length=20,
        choices=Sport.choices,
        default=Sport.PADEL,
        db_index=True,
    )
    current_season_points = models.PositiveIntegerField(
        "Очки текущего сезона",
        default=0,
    )
    season_name = models.CharField("Название сезона", max_length=20, default="")
    season_year = models.IntegerField("Год сезона", default=0)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)

    class Meta:
        verbose_name = "Сезонные очки вида спорта"
        verbose_name_plural = "Сезонные очки видов спорта"
        constraints = [
            models.UniqueConstraint(
                fields=["player", "sport"],
                name="tournaments_sport_season_points_uniq",
            )
        ]
        ordering = ["-current_season_points"]

    def __str__(self) -> str:
        return (
            f"{self.player}: {self.current_season_points} ({self.get_sport_display()})"
        )


class SeasonArchive(models.Model):
    """Архив результатов сезонов для Зала Славы.

    Сохраняет итоговые результаты игроков по завершении сезона.
    """

    player = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="season_archives",
        verbose_name="Игрок",
    )
    sport = models.CharField(
        "Вид спорта",
        max_length=20,
        choices=Sport.choices,
        default=Sport.TENNIS,
        db_index=True,
    )
    season_name = models.CharField(
        "Название сезона",
        max_length=20,
        help_text="'Зима' или 'Лето'",
    )
    season_year = models.IntegerField(
        "Год сезона",
        help_text="Год сезона (для зимы - год начала, для лета - текущий год)",
    )
    final_points = models.PositiveIntegerField(
        "Итоговые очки",
        help_text="Количество сезонных очков, накопленных за сезон",
    )
    final_rank = models.PositiveIntegerField(
        "Итоговое место",
        help_text="Место игрока в рейтинге сезона",
        null=True,
        blank=True,
    )
    archived_at = models.DateTimeField(
        "Дата архивации",
        auto_now_add=True,
        help_text="Когда сезон был завершён и результаты заархивированы",
    )

    class Meta:
        verbose_name = "Архив сезона"
        verbose_name_plural = "Архивы сезонов"
        unique_together = ("player", "season_name", "season_year", "sport")
        ordering = ["-season_year", "-season_name", "-final_points"]
        indexes = [
            models.Index(fields=["season_name", "season_year", "-final_points"]),
        ]

    def __str__(self) -> str:
        return f"{self.player}: {self.final_points} очков, место {self.final_rank or '?'} ({self.season_name} {self.season_year})"


class TournamentOutreachStatus(models.TextChoices):
    """Статус коммуникации с игроком по конкретному турниру."""

    PARTICIPATING = "participating", "Участвует"
    THINKING = "thinking", "Думает"
    CALLBACK = "callback", "Перезвонить"
    PROMISED = "promised", "Обещал сыграть"
    NO_ANSWER = "no_answer", "Не дозвонился"
    DECLINED = "declined", "Отказался"
    WRONG_DATES = "wrong_dates", "Не подходят даты"
    BUSY_INJURY = "busy_injury", "Занят / травма"


POSSIBLE_OUTREACH_STATUSES: frozenset[str] = frozenset(
    {
        "thinking",
        "callback",
        "promised",
    }
)

DECLINED_OUTREACH_STATUSES: frozenset[str] = frozenset(
    {
        "declined",
        "wrong_dates",
        "busy_injury",
    }
)


class TournamentOutreachActionType(models.TextChoices):
    """Тип события в истории CRM-взаимодействий по турниру."""

    CALL = "call", "Звонок"
    STATUS_CHANGE = "status_change", "Смена статуса"
    CALLBACK_SCHEDULED = "callback_scheduled", "Назначен перезвон"
    NOTE_UPDATE = "note_update", "Заметка"
    ADDED_PARTICIPANT = "added_participant", "Добавлен в участники"
    REMOVED_PARTICIPANT = "removed_participant", "Убран из участников"


class TournamentPlayerOutreach(models.Model):
    """Текущее состояние прозвона, статуса и заметки по игроку в рамках турнира."""

    tournament = models.ForeignKey(
        Tournament,
        on_delete=models.CASCADE,
        related_name="outreach_records",
        verbose_name="Турнир",
    )
    player = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="tournament_outreach_records",
        verbose_name="Игрок",
    )
    status = models.CharField(
        "Статус",
        max_length=32,
        choices=TournamentOutreachStatus.choices,
        blank=True,
        default="",
        db_index=True,
    )
    callback_date = models.DateField(
        "Дата перезвона",
        null=True,
        blank=True,
        db_index=True,
    )
    callback_reminder_sent_at = models.DateTimeField(
        "Напоминание о перезвоне отправлено",
        null=True,
        blank=True,
    )
    note = models.TextField("Заметка", blank=True, default="")
    last_called_at = models.DateTimeField(
        "Дата последнего звонка",
        null=True,
        blank=True,
        db_index=True,
    )
    last_called_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tournament_outreach_calls",
        verbose_name="Кто звонил",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tournament_outreach_updates",
        verbose_name="Последний редактор",
    )
    created_at = models.DateTimeField("Создано", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)

    class Meta:
        verbose_name = "Статус игрока в турнире (CRM)"
        verbose_name_plural = "Статусы игроков в турнирах (CRM)"
        constraints = [
            models.UniqueConstraint(
                fields=["tournament", "player"],
                name="unique_tournament_player_outreach",
            )
        ]
        indexes = [
            models.Index(
                fields=["status", "callback_date", "callback_reminder_sent_at"],
                name="tour_outreach_callback_idx",
            ),
            models.Index(
                fields=["player", "-updated_at"],
                name="tour_outreach_player_upd_idx",
            ),
        ]

    def __str__(self) -> str:
        status_label = self.get_status_display() if self.status else "Без статуса"
        return f"{self.tournament.name} — {self.player} ({status_label})"

    @property
    def bucket(self) -> str:
        """Вернуть логическую колонку виджета для данного статуса."""
        if self.status == TournamentOutreachStatus.PARTICIPATING:
            return "selected"
        if self.status in POSSIBLE_OUTREACH_STATUSES:
            return "possible"
        if self.status in DECLINED_OUTREACH_STATUSES:
            return "declined"
        return "available"


class TournamentOutreachLog(models.Model):
    """Журнал всех действий администратора с игроком по турнирам для CRM."""

    outreach = models.ForeignKey(
        TournamentPlayerOutreach,
        on_delete=models.CASCADE,
        related_name="logs",
        null=True,
        blank=True,
        verbose_name="Карточка прозвона",
    )
    tournament = models.ForeignKey(
        Tournament,
        on_delete=models.CASCADE,
        related_name="outreach_logs",
        verbose_name="Турнир",
    )
    player = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="outreach_logs",
        verbose_name="Игрок",
    )
    action_type = models.CharField(
        "Действие",
        max_length=32,
        choices=TournamentOutreachActionType.choices,
        db_index=True,
    )
    status_after = models.CharField(
        "Статус после действия",
        max_length=32,
        choices=TournamentOutreachStatus.choices,
        blank=True,
        default="",
    )
    callback_date = models.DateField(
        "Дата перезвона",
        null=True,
        blank=True,
    )
    note = models.TextField("Заметка / комментарий", blank=True, default="")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tournament_outreach_actions",
        verbose_name="Администратор",
    )
    created_at = models.DateTimeField("Дата и время", auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = "Запись CRM-истории турнира"
        verbose_name_plural = "CRM-история по турнирам"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(
                fields=["player", "-created_at"],
                name="tour_outreach_log_player_idx",
            ),
            models.Index(
                fields=["tournament", "player", "-created_at"],
                name="tour_outreach_log_tour_pl_idx",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"{self.player} · {self.tournament.name} · {self.get_action_type_display()}"
        )
