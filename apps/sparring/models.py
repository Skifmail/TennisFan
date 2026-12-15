"""
Sparring models.
"""

import math
from typing import TypedDict, cast

from django.db import models

from apps.core.sports import Sport
from apps.users.models import Player, SkillLevel


def split_skill_levels(raw: str | None) -> list[str]:
    """Разобрать сохранённые желаемые уровни в список кодов.

    Args:
        raw: Строка с кодами уровней через запятую (или пустое значение).

    Returns:
        list[str]: Коды уровней без пустых элементов.
    """
    return [code for code in (raw or "").split(",") if code]


def skill_levels_label(raw: str | None) -> str:
    """Собрать человекочитаемые названия уровней для карточек и писем.

    Args:
        raw: Строка с кодами уровней через запятую.

    Returns:
        str: Названия уровней через запятую.
    """
    mapping = dict(SkillLevel.choices)
    return ", ".join(mapping.get(code, code) for code in split_skill_levels(raw))


class SparringMatchType(models.TextChoices):
    """Тип матча: одиночный или парный."""

    SINGLES = "singles", "Одиночная"
    DOUBLES = "doubles", "Парная"


class SparringPreferredGender(models.TextChoices):
    """Предпочтительный пол (для одиночных — соперник; для парных — категория: мужской/женский парный, микст)."""

    MALE = "male", "Мужчины"
    FEMALE = "female", "Женщины"
    OPEN = "open", "Любой"
    MIXED = "mixed", "Микст"  # для парных: мужчина + женщина в паре


class SparringRequest(models.Model):
    """Sparring partner request."""

    class Status(models.TextChoices):
        ACTIVE = "active", "Активна"
        CLOSED = "closed", "Закрыта"

    player = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="sparring_requests",
        verbose_name="Игрок",
    )
    city = models.CharField("Населённый пункт", max_length=100)
    desired_category = models.CharField(
        "Желаемый уровень силы",
        max_length=100,
        blank=True,
        help_text="Коды уровней через запятую: можно выбрать несколько.",
    )
    description = models.TextField(
        "Описание", help_text="Опишите себя, когда и где хотите играть"
    )
    preferred_days = models.CharField(
        "Предпочтительные дни", max_length=100, blank=True
    )
    preferred_time = models.CharField(
        "Предпочтительное время", max_length=100, blank=True
    )

    # Детальные предпочтения
    desired_partner_age_min = models.PositiveIntegerField(
        "Минимальный возраст партнера",
        null=True,
        blank=True,
        help_text="Желаемый минимальный возраст партнера для спарринга",
    )
    desired_partner_age_max = models.PositiveIntegerField(
        "Максимальный возраст партнера",
        null=True,
        blank=True,
        help_text="Желаемый максимальный возраст партнера для спарринга",
    )
    preferred_location = models.CharField(
        "Предпочтительное место",
        max_length=200,
        blank=True,
        help_text="Конкретное место или район для игры (например, название корта или района)",
    )

    is_friendly = models.BooleanField(
        "Дружеский матч",
        default=False,
        help_text="Если отмечено, результат матча не влияет на рейтинг и силу",
    )

    sport = models.CharField(
        "Вид спорта",
        max_length=20,
        choices=Sport.choices,
        default=Sport.TENNIS,
        db_index=True,
    )
    match_type = models.CharField(
        "Тип матча",
        max_length=20,
        choices=SparringMatchType.choices,
        default=SparringMatchType.SINGLES,
    )
    preferred_gender = models.CharField(
        "Предпочтительный пол",
        max_length=20,
        choices=SparringPreferredGender.choices,
        default=SparringPreferredGender.OPEN,
        help_text="Для одиночных: пол соперника. Для парных: мужской/женский парный, любой или микст.",
    )

    status = models.CharField(
        "Статус", max_length=20, choices=Status.choices, default=Status.ACTIVE
    )
    confirmation_deadline = models.DateTimeField(
        "Подтвердить отклики до",
        null=True,
        blank=True,
        help_text="Если автор не обработает отклик до этого времени, матч создастся автоматически.",
    )
    auto_accept = models.BooleanField(
        "Автоматически создавать матч",
        default=True,
        help_text="Принять первый подходящий отклик, если автор не ответил до дедлайна.",
    )
    match = models.ForeignKey(
        "tournaments.Match",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sparring_single_request",
        verbose_name="Созданный матч",
    )
    matched_at = models.DateTimeField("Матч создан", null=True, blank=True)

    created_at = models.DateTimeField("Создано", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)

    class Meta:
        verbose_name = "Заявка на спарринг"
        verbose_name_plural = "Заявки на спарринг"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "confirmation_deadline"]),
        ]

    def __str__(self) -> str:
        return f"Спарринг: {self.player} в {self.city}"

    @property
    def desired_category_list(self) -> list[str]:
        """Выбранные желаемые уровни силы соперника."""
        return split_skill_levels(self.desired_category)

    @property
    def desired_categories_display(self) -> str:
        """Названия выбранных уровней силы через запятую."""
        return skill_levels_label(self.desired_category)

    def has_responses(self) -> bool:
        """Return True if at least one user has responded to this request."""
        return bool(self.responses.exists())

    def contact_links(self) -> list["SparringContact"]:
        """Собрать контакты автора для откликнувшегося после создания матча."""
        from .contacts import build_sparring_contacts

        return build_sparring_contacts(self.player)

    @property
    def confirmation_hours_left(self) -> int | None:
        """Сколько часов осталось автору (округление вверх)."""
        if not self.confirmation_deadline or self.match_id:
            return None
        from django.utils import timezone

        seconds = (self.confirmation_deadline - timezone.now()).total_seconds()
        if seconds <= 0:
            return 0
        return int(max(1, math.ceil(seconds / 3600)))

    def refresh_confirmation_deadline(self) -> None:
        """Пересчитать дедлайн по самому раннему ожидающему отклику."""
        from django.db.models import Min

        if self.match_id or self.status != self.Status.ACTIVE:
            self.confirmation_deadline = None
            return
        earliest = self.responses.filter(
            status=SparringResponse.ResponseStatus.PENDING,
            expires_at__isnull=False,
        ).aggregate(value=Min("expires_at"))["value"]
        self.confirmation_deadline = earliest


class SparringContact(TypedDict):
    """Контакт игрока: читаемое значение и необязательная ссылка для перехода."""

    key: str
    label: str
    value: str
    url: str
    external: bool


class SparringResponse(models.Model):
    """User response to a sparring request (отклик)."""

    class ContactMethod(models.TextChoices):
        TELEGRAM = "telegram", "Telegram"
        WHATSAPP = "whatsapp", "WhatsApp"
        MAX = "max", "Max"

    class ResponseStatus(models.TextChoices):
        PENDING = "pending", "Ожидает рассмотрения"
        ACCEPTED = "accepted", "Принят"
        REJECTED = "rejected", "Отклонен"
        EXPIRED = "expired", "Истёк"

    sparring_request = models.ForeignKey(
        SparringRequest,
        on_delete=models.CASCADE,
        related_name="responses",
        verbose_name="Заявка",
    )
    respondent = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="sparring_responses",
        verbose_name="Кто откликнулся",
    )
    contact_method = models.CharField(
        "Способ связи",
        max_length=20,
        choices=ContactMethod.choices,
    )
    status = models.CharField(
        "Статус отклика",
        max_length=20,
        choices=ResponseStatus.choices,
        default=ResponseStatus.PENDING,
    )
    expires_at = models.DateTimeField(
        "Действует до",
        null=True,
        blank=True,
        help_text="После этого времени отклик перестаёт блокировать автора заявки.",
    )
    accepted_at = models.DateTimeField("Принят", null=True, blank=True)
    created_at = models.DateTimeField("Создано", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)

    class Meta:
        verbose_name = "Отклик на спарринг"
        verbose_name_plural = "Отклики на спарринг"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["sparring_request", "respondent"],
                name="sparring_unique_response_per_user",
            )
        ]

    def __str__(self) -> str:
        return f"{self.respondent} → {self.sparring_request}"

    def contact_links(self) -> list[SparringContact]:
        """Собрать все контакты откликнувшегося игрока для автора заявки.

        Returns:
            Список способов связи с ключом,
            подписью, отображаемым значением и ссылкой.
        """
        from .contacts import build_sparring_contacts

        return build_sparring_contacts(self.respondent)

    def primary_contact(self) -> SparringContact | None:
        """Вернуть рабочую ссылку на выбранный при отклике способ связи.

        Returns:
            Выбранный контакт или первая доступная ссылка, если указанный
            способ связи больше не заполнен или задан только текстом.
        """
        links = [link for link in self.contact_links() if link["url"]]
        for link in links:
            if link["key"] == self.contact_method:
                return link
        return links[0] if links else None


class SparringInvitation(models.Model):
    """Прямое приглашение на спарринг по поиску игрока (ФИО или email)."""

    class Status(models.TextChoices):
        PENDING = "pending", "Ожидает ответа"
        ACCEPTED = "accepted", "Принято"
        REJECTED = "rejected", "Отклонено"
        CANCELLED = "cancelled", "Отменено"

    inviter = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="sparring_invitations_sent",
        verbose_name="Кто пригласил",
    )
    invitee = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="sparring_invitations_received",
        verbose_name="Кого пригласили",
    )
    is_friendly = models.BooleanField(
        "Дружеская игра",
        default=False,
        help_text="Без влияния на рейтинг и силу",
    )
    proposed_date = models.DateField(
        "Предполагаемая дата игры",
        null=True,
        blank=True,
    )
    status = models.CharField(
        "Статус",
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    match = models.ForeignKey(
        "tournaments.Match",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sparring_invitation_records",
        verbose_name="Матч",
    )
    created_at = models.DateTimeField("Создано", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)

    class Meta:
        verbose_name = "Приглашение на спарринг"
        verbose_name_plural = "Приглашения на спарринг"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["inviter", "status"]),
            models.Index(fields=["invitee", "status"]),
        ]

    def __str__(self) -> str:
        return f"{self.inviter} → {self.invitee} ({self.get_status_display()})"


class SparringReminderStage(models.TextChoices):
    """Этапы напоминаний участникам спаррингового матча."""

    D3 = "d3", "За 3 дня до дедлайна"
    D1 = "d1", "За 1 день до дедлайна"
    D0 = "d0", "В день дедлайна"
    OVERDUE1 = "overdue1", "Через день после дедлайна"
    OVERDUE3 = "overdue3", "Через три дня после дедлайна"


class SparringMatchReminder(models.Model):
    """Отметка об уже отправленном напоминании по этапу матча."""

    match = models.ForeignKey(
        "tournaments.Match",
        on_delete=models.CASCADE,
        related_name="sparring_reminders",
        verbose_name="Матч",
    )
    stage = models.CharField(
        "Этап", max_length=20, choices=SparringReminderStage.choices
    )
    sent_at = models.DateTimeField("Отправлено", auto_now_add=True)

    class Meta:
        db_table = "sparring_match_reminder"
        verbose_name = "Напоминание о спарринге"
        verbose_name_plural = "Напоминания о спаррингах"
        constraints = [
            models.UniqueConstraint(
                fields=["match", "stage"],
                name="sparring_unique_reminder_stage_per_match",
            )
        ]
        indexes = [
            models.Index(fields=["match", "stage"]),
        ]

    def __str__(self) -> str:
        return f"{self.match} — {self.get_stage_display()}"


# ---------------------------------------------------------------------------
# Парный спарринг 2×2: формирование команд через MatchRequest / Team / JoinRequest
# ---------------------------------------------------------------------------


class DoublesMatchRequestStatus(models.TextChoices):
    OPEN = "open", "Открыта"
    FORMING = "forming", "Формирование"
    READY = "ready", "Готова к подтверждению"
    CONFIRMED = "confirmed", "Подтверждена (матч создан)"
    CANCELLED = "cancelled", "Отменена"


class DoublesMatchKind(models.TextChoices):
    """Тип парного спарринга."""

    CLASSIC = "classic", "Парный 2×2"
    TEAM = "team", "Командный спарринг"


class TeamSide(models.TextChoices):
    AUTHOR = "author", "Команда автора"
    OPPONENT = "opponent", "Команда соперников"


class DoublesJoinRequestStatus(models.TextChoices):
    PENDING = "pending", "Ожидает"
    ACCEPTED = "accepted", "Принят"
    REJECTED = "rejected", "Отклонён"
    CANCELLED = "cancelled", "Отменён заявителем"
    EXPIRED = "expired", "Истёк"


class DoublesMatchRequest(models.Model):
    """
    Заявка на формирование парного матча 2×2.
    У автора всегда есть команда (author_team), команда соперников создаётся при первом принятом отклике.
    """

    status = models.CharField(
        max_length=20,
        choices=DoublesMatchRequestStatus.choices,
        default=DoublesMatchRequestStatus.OPEN,
        db_index=True,
        verbose_name="Статус",
    )
    kind = models.CharField(
        max_length=20,
        choices=DoublesMatchKind.choices,
        default=DoublesMatchKind.CLASSIC,
        db_index=True,
        verbose_name="Тип заявки",
        help_text="Парный матч 2×2 или командный спарринг.",
    )
    sport = models.CharField(
        "Вид спорта",
        max_length=20,
        choices=Sport.choices,
        default=Sport.TENNIS,
        db_index=True,
    )
    created_by = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="doubles_match_requests_created",
        verbose_name="Автор заявки",
    )
    city = models.CharField("Населённый пункт", max_length=100, blank=True)
    preferred_gender = models.CharField(
        "Предпочтительный пол",
        max_length=20,
        blank=True,
    )
    is_friendly = models.BooleanField("Дружеский матч", default=False)
    description = models.TextField("Описание", blank=True)

    preferred_days = models.CharField(
        "Предпочтительные дни", max_length=100, blank=True
    )
    preferred_time = models.CharField(
        "Предпочтительное время", max_length=100, blank=True
    )
    desired_level = models.CharField(
        "Желаемый уровень партнёров",
        max_length=100,
        blank=True,
        help_text="Коды уровней через запятую: можно выбрать несколько.",
    )
    desired_age_min = models.PositiveIntegerField(
        "Минимальный возраст партнёров",
        null=True,
        blank=True,
    )
    desired_age_max = models.PositiveIntegerField(
        "Максимальный возраст партнёров",
        null=True,
        blank=True,
    )
    preferred_location = models.CharField(
        "Предпочтительное место",
        max_length=200,
        blank=True,
    )

    created_at = models.DateTimeField("Создано", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)
    confirmed_at = models.DateTimeField("Подтверждено", null=True, blank=True)

    match = models.ForeignKey(
        "tournaments.Match",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="doubles_match_request",
        verbose_name="Матч",
    )

    class Meta:
        db_table = "doubles_sparring_match_request"
        verbose_name = "Заявка на парный спарринг 2×2"
        verbose_name_plural = "Заявки на парный спарринг 2×2"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"Парный спарринг #{self.pk} ({self.get_status_display()})"

    @property
    def desired_level_list(self) -> list[str]:
        """Выбранные желаемые уровни силы партнёров."""
        return split_skill_levels(self.desired_level)

    @property
    def desired_levels_display(self) -> str:
        """Названия выбранных уровней партнёров через запятую."""
        return skill_levels_label(self.desired_level)

    def _team_for_side(self, side: str) -> "DoublesTeam | None":
        """Вернуть команду заявки по стороне без лишнего запроса при prefetch."""
        for team in self.teams.all():
            if team.side == side:
                return cast("DoublesTeam", team)
        return None

    @property
    def author_team(self) -> "DoublesTeam | None":
        """Команда автора, если уже создана."""
        return self._team_for_side(cast(str, TeamSide.AUTHOR))

    @property
    def opponent_team(self) -> "DoublesTeam | None":
        """Команда соперников, если уже создана."""
        return self._team_for_side(cast(str, TeamSide.OPPONENT))

    def member_contacts(
        self, exclude_player_id: int | None = None
    ) -> list[tuple[Player, list["SparringContact"]]]:
        """Собрать контакты участников обеих команд для разрешённого зрителя.

        Право зрителя на контакты проверяет вызывающий код: контакты
        открываются только после создания матча и только его участникам.

        Args:
            exclude_player_id: Игрок, чьи контакты не нужны (обычно сам зритель).

        Returns:
            Пары «игрок — контакты» в порядке команд и участников.
        """
        from .contacts import build_sparring_contacts

        result: list[tuple[Player, list[SparringContact]]] = []
        for team in self.teams.all():
            for member in team.members.all():
                if member.player_id == exclude_player_id:
                    continue
                result.append((member.player, build_sparring_contacts(member.player)))
        return result


class DoublesTeam(models.Model):
    """Команда в рамках заявки на парный матч. Не более 2 участников."""

    match_request = models.ForeignKey(
        DoublesMatchRequest,
        on_delete=models.CASCADE,
        related_name="teams",
        verbose_name="Заявка",
    )
    side = models.CharField(
        max_length=20,
        choices=TeamSide.choices,
        verbose_name="Сторона",
    )

    class Meta:
        db_table = "doubles_sparring_team"
        verbose_name = "Команда (парный спарринг)"
        verbose_name_plural = "Команды (парный спарринг)"
        constraints = [
            models.UniqueConstraint(
                fields=["match_request", "side"],
                name="doubles_team_unique_side_per_request",
            ),
        ]
        indexes = [
            models.Index(fields=["match_request", "side"]),
        ]

    def __str__(self) -> str:
        return f"{self.get_side_display()} (заявка #{self.match_request_id})"

    @property
    def is_full(self) -> bool:
        return bool(self.members.count() >= 2)


class DoublesTeamMember(models.Model):
    """Участник команды. В команде не более 2 человек."""

    team = models.ForeignKey(
        DoublesTeam,
        on_delete=models.CASCADE,
        related_name="members",
        verbose_name="Команда",
    )
    player = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="doubles_team_memberships",
        verbose_name="Игрок",
    )
    is_captain = models.BooleanField("Капитан команды", default=False)

    class Meta:
        db_table = "doubles_sparring_team_member"
        verbose_name = "Участник команды (парный спарринг)"
        verbose_name_plural = "Участники команд (парный спарринг)"
        constraints = [
            models.UniqueConstraint(
                fields=["team", "player"],
                name="doubles_team_member_unique_player_per_team",
            ),
        ]
        indexes = [
            models.Index(fields=["team"]),
            models.Index(fields=["player"]),
        ]

    def __str__(self) -> str:
        return f"{self.player} в {self.team}"


class DoublesJoinRequest(models.Model):
    """
    Заявка на присоединение к формируемому матчу (одиночкой или парой).
    target_side — в какую команду хотят: author или opponent.
    """

    match_request = models.ForeignKey(
        DoublesMatchRequest,
        on_delete=models.CASCADE,
        related_name="join_requests",
        verbose_name="Заявка на матч",
    )
    target_side = models.CharField(
        max_length=20,
        choices=TeamSide.choices,
        verbose_name="Целевая команда",
    )
    status = models.CharField(
        max_length=20,
        choices=DoublesJoinRequestStatus.choices,
        default=DoublesJoinRequestStatus.PENDING,
        db_index=True,
        verbose_name="Статус",
    )
    created_by = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="doubles_join_requests_created",
        verbose_name="Кто подал заявку",
    )
    created_at = models.DateTimeField("Создано", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлено", auto_now=True)
    processed_at = models.DateTimeField("Обработано", null=True, blank=True)
    expires_at = models.DateTimeField(
        "Действует до",
        null=True,
        blank=True,
        db_index=True,
        help_text="После этого времени отклик перестаёт ждать решения автора.",
    )

    class Meta:
        db_table = "doubles_sparring_join_request"
        verbose_name = "Заявка на присоединение (парный спарринг)"
        verbose_name_plural = "Заявки на присоединение (парный спарринг)"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["match_request", "status"]),
        ]

    def __str__(self) -> str:
        return f"Отклик #{self.pk} → заявка #{self.match_request_id} ({self.get_status_display()})"


class DoublesJoinRequestMember(models.Model):
    """Игроки в заявке на присоединение: 1 (solo) или 2 (pair)."""

    join_request = models.ForeignKey(
        DoublesJoinRequest,
        on_delete=models.CASCADE,
        related_name="members",
        verbose_name="Заявка на присоединение",
    )
    player = models.ForeignKey(
        Player,
        on_delete=models.CASCADE,
        related_name="doubles_join_request_memberships",
        verbose_name="Игрок",
    )
    order = models.PositiveSmallIntegerField("Порядок", default=1)

    class Meta:
        db_table = "doubles_sparring_join_request_member"
        verbose_name = "Участник заявки на присоединение"
        verbose_name_plural = "Участники заявок на присоединение"
        constraints = [
            models.UniqueConstraint(
                fields=["join_request", "player"],
                name="doubles_join_req_member_unique_player",
            ),
            models.UniqueConstraint(
                fields=["join_request", "order"],
                name="doubles_join_req_member_unique_order",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.player} (порядок {self.order}) в отклике #{self.join_request_id}"
