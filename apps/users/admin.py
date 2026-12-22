"""Users admin configuration."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any, cast

from django import forms
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.db.models import Count, Max, Min, Q, QuerySet, Sum
from django.http import HttpRequest, HttpResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe

from apps.tournaments.postpayment import phone_to_tel_href

from .models import (
    Notification,
    NtrpTestResult,
    Player,
    PlayerCRM,
    PlayerSportProfile,
    SkillLevel,
    User,
)
from .skill_levels import skill_with_ntrp


def _case_variants_for_cyrillic(value: str) -> list[str]:
    """
    Сгенерировать варианты регистра для поиска по кириллице.

    Поиск выполняется через case-sensitive `contains`, поэтому для регистронезависимости
    подставляем варианты: `lower/upper/title`.

    Args:
        value: Исходная строка токена поиска.

    Returns:
        Список уникальных вариантов, пригодных для `__contains`.
    """

    variants = [value, value.lower(), value.upper(), value.title()]
    # Убираем дубликаты с сохранением порядка.
    return list(dict.fromkeys(v for v in variants if v))


def _phone_variants_for_search(token: str) -> list[str]:
    """
    Нормализовать телефонный токен для поиска в `User.phone`.

    Поддерживаются варианты ввода:
    - `+79381138222`
    - `79381138222`
    - `9381138222`

    Args:
        token: Строка из поля поиска админки.

    Returns:
        Список вариантов, которые можно подставлять в `__contains`.
    """

    digits = "".join(ch for ch in token if ch.isdigit())
    if not digits:
        return []

    normalized_digits: str | None = None
    if len(digits) == 11:
        if digits.startswith("8"):
            normalized_digits = "7" + digits[1:]
        elif digits.startswith("7"):
            normalized_digits = digits
    elif len(digits) == 10:
        # Для РФ 10 цифр обычно начинаются с 9 (9XXXXXXXXX), приводим к 7XXXXXXXXXX.
        normalized_digits = "7" + digits

    if not normalized_digits:
        return []

    alt8_digits = "8" + normalized_digits[1:]
    variants = [
        f"+{normalized_digits}",
        normalized_digits,
        f"+{alt8_digits}",
        alt8_digits,
    ]
    return list(dict.fromkeys(variants))


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    """Admin configuration for User model."""

    def get_deleted_objects(
        self, objs: Sequence[User] | QuerySet[User], request: HttpRequest
    ) -> tuple[list[Any], dict[str, int], set[str], list[Any]]:
        """Разрешает суперпользователю удалить аккаунт вместе с его историей.

        Запрет ручного удаления уведомлений и журналов не должен блокировать
        каскадное удаление аккаунта. Список последствий и защищённых объектов
        сохраняется для штатного экрана подтверждения Django.
        """
        deleted, counts, permissions, protected = super().get_deleted_objects(
            objs, request
        )
        if cast(User, request.user).is_superuser:
            permissions = set()
        return deleted, counts, permissions, protected

    readonly_fields = (
        "last_login",
        "date_joined",
        "legal_acceptances_summary",
        "subscription_summary",
        "payment_methods_summary",
        "payments_summary",
    )

    list_display = (
        "email",
        "first_name",
        "last_name",
        "phone",
        "is_staff",
        "is_active",
    )
    list_filter = ("is_staff", "is_active")
    search_fields = ("email", "first_name", "last_name", "phone")
    ordering = ("email",)

    fieldsets = (
        (None, {"fields": ("email", "password")}),
        ("Персональная информация", {"fields": ("first_name", "last_name", "phone")}),
        (
            "Юридические фиксации",
            {"fields": ("legal_acceptances_summary",)},
        ),
        (
            "Подписка и автосписания",
            {"fields": ("subscription_summary", "payment_methods_summary")},
        ),
        (
            "Платежи",
            {"fields": ("payments_summary",)},
        ),
        (
            "Права доступа",
            {
                "fields": (
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                )
            },
        ),
        ("Даты", {"fields": ("last_login", "date_joined")}),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": (
                    "email",
                    "password1",
                    "password2",
                    "first_name",
                    "last_name",
                ),
            },
        ),
    )

    def get_search_results(
        self,
        request: HttpRequest,
        queryset: QuerySet[User],
        search_term: str,
    ) -> tuple[QuerySet[User], bool]:
        """
        Выполнить поиск по email/ФИО/телефону с учетом регистра кириллицы.

        Args:
            request: Текущий HTTP-запрос админки.
            queryset: Базовый queryset для фильтрации.
            search_term: Строка поиска из формы админки.

        Returns:
            Кортеж (queryset, may_have_duplicates).
        """

        if not search_term:
            return queryset, False

        tokens = [t for t in search_term.split() if t]
        if not tokens:
            return queryset, False

        combined_q = Q()
        for token in tokens:
            email_q = Q(email__icontains=token)

            name_q = Q()
            for variant in _case_variants_for_cyrillic(token):
                name_q |= Q(last_name__contains=variant)
                name_q |= Q(first_name__contains=variant)

            token_q = email_q | name_q

            phone_variants = _phone_variants_for_search(token)
            if phone_variants:
                phone_q = Q()
                for variant in phone_variants:
                    phone_q |= Q(phone__contains=variant)
                token_q |= phone_q

            combined_q &= token_q

        return queryset.filter(combined_q), False

    @admin.display(description="Согласия и акцепты")
    def legal_acceptances_summary(self, obj: User | None) -> str:
        """Показать сводку по юридическим согласиям пользователя.

        Args:
            obj (User | None): Пользователь, открытый в админке.

        Returns:
            str: HTML-блок со списком юридических согласий.
        """
        if obj is None:
            return "Сохраните пользователя, чтобы увидеть историю согласий."

        from apps.core.models import LegalAcceptanceLog, TelegramTransferConsentLog

        legal_logs = LegalAcceptanceLog.objects.filter(user=obj).order_by(
            "-accepted_at"
        )[:10]
        telegram_logs = TelegramTransferConsentLog.objects.filter(user=obj).order_by(
            "-consented_at"
        )[:5]

        sections: list[str] = []

        if legal_logs:
            legal_rows = format_html_join(
                "",
                "<li><strong>{}</strong>: {}<br><span style='color:#666'>версия {}, источник {}, IP {}</span></li>",
                (
                    (
                        log.get_document_slug_display(),
                        log.accepted_at.strftime("%d.%m.%Y %H:%M"),
                        log.document_version,
                        log.source,
                        log.ip_address or "не указан",
                    )
                    for log in legal_logs
                ),
            )
            sections.append(
                str(
                    format_html(
                        "<div><strong>Сайт:</strong><ul style='margin:8px 0 0 18px'>{}</ul></div>",
                        legal_rows,
                    )
                )
            )
        else:
            sections.append("<div><strong>Сайт:</strong> фиксаций пока нет.</div>")

        if telegram_logs:
            telegram_rows = format_html_join(
                "",
                "<li>{} — версия {}, IP {}</li>",
                (
                    (
                        log.consented_at.strftime("%d.%m.%Y %H:%M"),
                        log.consent_version,
                        log.ip_address or "не указан",
                    )
                    for log in telegram_logs
                ),
            )
            sections.append(
                str(
                    format_html(
                        "<div style='margin-top:12px'><strong>Telegram:</strong><ul style='margin:8px 0 0 18px'>{}</ul></div>",
                        telegram_rows,
                    )
                )
            )
        else:
            sections.append(
                "<div style='margin-top:12px'><strong>Telegram:</strong> согласий нет.</div>"
            )

        return cast(str, mark_safe("".join(sections)))

    @admin.display(description="Подписка")
    def subscription_summary(self, obj: User | None) -> str:
        """Показать сводку по текущей подписке пользователя.

        Args:
            obj (User | None): Пользователь, открытый в админке.

        Returns:
            str: HTML-блок с данными о подписке.
        """
        if obj is None:
            return "Сохраните пользователя, чтобы увидеть подписку."

        try:
            subscription = obj.subscription
        except Exception:
            return "Подписка отсутствует."

        current_status = subscription.status_display
        cancelled_at = (
            subscription.cancelled_at.strftime("%d.%m.%Y %H:%M")
            if subscription.cancelled_at
            else "нет"
        )
        return cast(
            str,
            format_html(
                "<div>"
                "<div><strong>Текущий тариф:</strong> {}</div>"
                "<div><strong>Статус:</strong> {}</div>"
                "<div><strong>Начало:</strong> {}</div>"
                "<div><strong>Окончание:</strong> {}</div>"
                "<div><strong>Отменена:</strong> {}</div>"
                "<div><strong>Баланс FT:</strong> {}</div>"
                "<div><strong>Населённый пункт покупки:</strong> {}</div>"
                "</div>",
                subscription.tier.get_name_display(),
                current_status,
                subscription.start_date.strftime("%d.%m.%Y %H:%M"),
                (
                    subscription.end_date.strftime("%d.%m.%Y %H:%M")
                    if subscription.end_date
                    else "бессрочно"
                ),
                cancelled_at,
                subscription.fancoin_balance,
                subscription.purchase_city or "не указан",
            ),
        )

    @admin.display(description="Сохранённые способы оплаты")
    def payment_methods_summary(self, obj: User | None) -> str:
        """Показать сохранённые карты и статус автосписания.

        Args:
            obj (User | None): Пользователь, открытый в админке.

        Returns:
            str: HTML-блок с картами пользователя.
        """
        if obj is None:
            return "Сохраните пользователя, чтобы увидеть способы оплаты."

        from apps.payments.models import SavedPaymentMethod

        methods = SavedPaymentMethod.objects.filter(user=obj).order_by("-created_at")
        if not methods:
            return "Сохранённых способов оплаты нет."

        rows = format_html_join(
            "",
            "<li><strong>{}</strong> — активна: {}, по подписке: {}, создана: {}</li>",
            (
                (
                    str(method),
                    "да" if method.is_active else "нет",
                    "да" if method.is_default_for_subscriptions else "нет",
                    method.created_at.strftime("%d.%m.%Y %H:%M"),
                )
                for method in methods
            ),
        )
        return cast(
            str,
            format_html("<ul style='margin:0 0 0 18px'>{}</ul>", rows),
        )

    @admin.display(description="История оплат")
    def payments_summary(self, obj: User | None) -> str:
        """Показать агрегированную сводку и последние оплаты пользователя.

        Args:
            obj (User | None): Пользователь, открытый в админке.

        Returns:
            str: HTML-блок со сводкой по оплатам.
        """
        if obj is None:
            return "Сохраните пользователя, чтобы увидеть историю оплат."

        from apps.payments.models import PaymentRecord

        payments = PaymentRecord.objects.filter(user=obj).order_by("-paid_at")
        total_paid = payments.aggregate(total=Sum("amount"))["total"] or Decimal("0")
        subscription_count = payments.filter(payment_type="subscription").count()
        tournament_count = payments.filter(payment_type="tournament").count()
        donation_count = payments.filter(payment_type="donation").count()

        if not payments.exists():
            return cast(
                str,
                mark_safe(
                    "<div>"
                    "<div><strong>Всего оплачено:</strong> 0 ₽</div>"
                    "<div><strong>История:</strong> пока пусто.</div>"
                    "</div>"
                ),
            )

        rows = format_html_join(
            "",
            "<li>{} — <strong>{} ₽</strong>, {}, {}, рекуррентный: {}</li>",
            (
                (
                    payment.paid_at.strftime("%d.%m.%Y %H:%M"),
                    payment.amount,
                    payment.get_payment_type_display(),
                    payment.item_label or "без названия",
                    "да" if payment.is_recurring else "нет",
                )
                for payment in payments[:10]
            ),
        )
        return cast(
            str,
            format_html(
                "<div>"
                "<div><strong>Всего оплачено:</strong> {} ₽</div>"
                "<div><strong>Подписок:</strong> {}, <strong>турниров:</strong> {}, <strong>донатов:</strong> {}</div>"
                "<div style='margin-top:12px'><strong>Последние оплаты:</strong><ul style='margin:8px 0 0 18px'>{}</ul></div>"
                "</div>",
                total_paid,
                subscription_count,
                tournament_count,
                donation_count,
                rows,
            ),
        )


class PlayerAdminForm(forms.ModelForm):
    """Форма редактирования игрока с числовым отображением уровней силы в селекте."""

    skill_level = forms.ChoiceField(
        choices=[(code, skill_with_ntrp(code)) for code, _ in SkillLevel.choices],
        label="Уровень силы",
        required=True,
    )

    class Meta:
        model = Player
        fields = "__all__"


class NtrpTestResultInline(admin.TabularInline):
    """Inline-отображение результатов теста NTRP в карточке игрока."""

    model = NtrpTestResult
    extra = 0
    can_delete = False
    readonly_fields = (
        "created_at",
        "source",
        "total_score",
        "level",
        "starting_points",
        "applied_to_rating",
        "answers_display",
    )
    fields = readonly_fields

    def has_add_permission(self, request, obj=None) -> bool:
        """Запретить ручное добавление результатов теста из админки."""
        return False

    @admin.display(description="Ответы по вопросам")
    def answers_display(self, obj: NtrpTestResult) -> str:
        """Отформатированные ответы на вопросы теста для отображения в админке.

        Табличное представление, адаптированное под мобильные устройства.

        Args:
            obj (NtrpTestResult): Экземпляр результата теста.

        Returns:
            str: HTML-разметка таблицы с ответами.
        """
        if not obj or not obj.answers:
            return "Ответы отсутствуют."

        rows: list[str] = []
        for raw in obj.answers:
            index_raw = raw.get("index")
            num = index_raw + 1 if isinstance(index_raw, int) else "—"
            score = raw.get("option_score")
            label = raw.get("option_label") or ""
            question = raw.get("question") or ""
            # Короткий заголовок вопроса + сам ответ
            answer_text = f"<div class='ntrp-answer-question'>{question}</div><div class='ntrp-answer-text'>{label}</div>"
            rows.append(
                f"<tr>"
                f"<td class='ntrp-cell-index'>{num}</td>"
                f"<td class='ntrp-cell-score'>{score if score is not None else '—'}</td>"
                f"<td class='ntrp-cell-answer'>{answer_text}</td>"
                f"</tr>"
            )

        table_html = """
<style>
  .ntrp-answers-table {
    width: 100%;
    border-collapse: collapse;
    margin: 0.5rem 0;
    font-size: 13px;
  }
  .ntrp-answers-table th,
  .ntrp-answers-table td {
    border: 1px solid #ddd;
    padding: 4px 6px;
    vertical-align: top;
    white-space: normal;
  }
  .ntrp-answers-table th {
    background: #f5f5f5;
    font-weight: 600;
    text-align: left;
  }
  .ntrp-answer-question {
    font-weight: 600;
    margin-bottom: 2px;
  }
  .ntrp-answer-text {
    font-weight: 400;
  }
</style>
<table class="ntrp-answers-table">
  <thead>
    <tr>
      <th>№</th>
      <th>Баллы</th>
      <th>Ответ</th>
    </tr>
  </thead>
  <tbody>
    __ROWS_PLACEHOLDER__
  </tbody>
</table>
"""

        table_html = table_html.replace("__ROWS_PLACEHOLDER__", "".join(rows))

        return cast(str, mark_safe(table_html))


class PlayerSportProfileInline(admin.TabularInline):
    """Профили силы по виду спорта."""

    model = PlayerSportProfile
    extra = 0
    fields = (
        "sport",
        "ntrp_level",
        "total_points",
        "hidden_rating",
        "skill_level",
        "matches_played",
        "matches_won",
        "entry_level_set",
    )


@admin.register(Player)
class PlayerAdmin(admin.ModelAdmin):
    """Admin configuration for Player model."""

    form = PlayerAdminForm
    inlines = (NtrpTestResultInline, PlayerSportProfileInline)
    ordering = ("-created_at",)

    class Media:
        """Подключить автодополнение населённых пунктов в карточке игрока."""

        js = ("js/city_autocomplete.js",)

    list_display = (
        "user_email",
        "user_last_name",
        "user_first_name",
        "is_verified",
        "country_display",
        "city",
        "skill_level_with_ntrp",
        "gender",
        "ntrp_level",
        "total_points",
        "matches_played",
        "matches_won",
        "is_bye",
        "is_legend",
        "is_hidden_on_home",
    )

    @admin.display(description="Страна", ordering="country")
    def country_display(self, obj: Player) -> str:
        """Вернуть флаг и локализованное название страны игрока."""
        flag = obj.country_flag_emoji
        name = obj.country_display_name
        return f"{flag} {name}".strip() if flag else name

    @admin.display(description="Email", ordering="user__email")
    def user_email(self, obj: Player) -> str:
        """Вернуть email пользователя игрока.

        Args:
            obj: Экземпляр игрока.

        Returns:
            Email пользователя.
        """

        return cast(str, obj.user.email)

    @admin.display(description="Фамилия", ordering="user__last_name")
    def user_last_name(self, obj: Player) -> str:
        """Вернуть фамилию пользователя игрока.

        Args:
            obj: Экземпляр игрока.

        Returns:
            Фамилия пользователя.
        """

        return cast(str, obj.user.last_name)

    @admin.display(description="Имя", ordering="user__first_name")
    def user_first_name(self, obj: Player) -> str:
        """Вернуть имя пользователя игрока.

        Args:
            obj: Экземпляр игрока.

        Returns:
            Имя пользователя.
        """

        return cast(str, obj.user.first_name)

    @admin.display(description="Уровень силы")
    def skill_level_with_ntrp(self, obj: Player) -> str:
        """Возвращает уровень силы с числовым диапазоном NTRP."""
        return skill_with_ntrp(obj.skill_level) if obj.skill_level else ""

    list_filter = (
        "country",
        "city",
        "skill_level",
        "gender",
        "forehand",
        "is_verified",
        "is_legend",
        "is_hidden_on_home",
        "is_bye",
    )
    search_fields = (
        "user__email",
        "user__first_name",
        "user__last_name",
        "user__phone",
    )
    list_editable = ("is_verified", "is_legend", "is_hidden_on_home")
    raw_id_fields = ("user",)
    readonly_fields = ("created_at", "updated_at")

    def get_search_results(
        self,
        request: HttpRequest,
        queryset: QuerySet[Player],
        search_term: str,
    ) -> tuple[QuerySet[Player], bool]:
        """
        Выполнить поиск по email/ФИО/телефону игрока с учетом регистра кириллицы.

        Args:
            request: Текущий HTTP-запрос админки.
            queryset: Базовый queryset для фильтрации.
            search_term: Строка поиска из формы админки.

        Returns:
            Кортеж (queryset, may_have_duplicates).
        """

        if not search_term:
            return queryset, False

        tokens = [t for t in search_term.split() if t]
        if not tokens:
            return queryset, False

        combined_q = Q()
        for token in tokens:
            email_q = Q(user__email__icontains=token)

            name_q = Q()
            for variant in _case_variants_for_cyrillic(token):
                name_q |= Q(user__last_name__contains=variant)
                name_q |= Q(user__first_name__contains=variant)

            token_q = email_q | name_q

            phone_variants = _phone_variants_for_search(token)
            if phone_variants:
                phone_q = Q()
                for variant in phone_variants:
                    phone_q |= Q(user__phone__contains=variant)
                token_q |= phone_q

            combined_q &= token_q

        return queryset.filter(combined_q), False

    fieldsets = (
        ("Пользователь", {"fields": ("user", "avatar")}),
        (
            "Основная информация",
            {
                "fields": (
                    "skill_level",
                    "birth_date",
                    "gender",
                    "forehand",
                    "country",
                    "city",
                    "age",
                )
            },
        ),
        ("О себе", {"fields": ("bio",)}),
        ("Уровень силы", {"fields": ("ntrp_level",)}),
        ("Контакты", {"fields": ("telegram", "whatsapp", "max_contact")}),
        ("Статистика", {"fields": ("total_points", "matches_played", "matches_won")}),
        ("Статус", {"fields": ("is_verified", "is_legend", "is_hidden_on_home")}),
        ("Даты", {"fields": ("created_at", "updated_at")}),
    )


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    """Сохраняет старую историю ЛК без обхода нового центра уведомлений.

    Attributes:
        list_display: История, прочтение, видимость и код события.
    """

    list_display = (
        "user",
        "message",
        "is_read",
        "is_visible",
        "event_key",
        "created_at",
    )
    list_filter = ("is_read", "is_visible", "event_key")
    search_fields = ("message", "user__email")

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Направляет ручную отправку в центр с проверкой каналов и аудитории.

        Args:
            request: Запрос администратора.

        Returns:
            False: отправка выполняется через ручные рассылки.
        """
        return False

    def has_change_permission(
        self, request: HttpRequest, obj: Notification | None = None
    ) -> bool:
        """Не позволяет подменить получателя или содержимое истории.

        Args:
            request: Запрос администратора.
            obj: Запись ЛК.

        Returns:
            False: доступна штатная страница просмотра Django Admin.
        """
        return False

    def has_delete_permission(
        self, request: HttpRequest, obj: Notification | None = None
    ) -> bool:
        """Сохраняет историю независимо от настроек доставки.

        Args:
            request: Запрос администратора.
            obj: Запись ЛК.

        Returns:
            False: записи не удаляются через старый интерфейс.
        """
        return False


_CRM_STATUS_TONES: dict[str, tuple[str, str, str]] = {
    "participating": ("#15803d", "rgba(22, 163, 74, 0.14)", "rgba(22, 163, 74, 0.35)"),
    "thinking": ("#b45309", "rgba(217, 119, 6, 0.14)", "rgba(217, 119, 6, 0.35)"),
    "callback": ("#c2410c", "rgba(234, 88, 12, 0.14)", "rgba(234, 88, 12, 0.35)"),
    "promised": ("#15803d", "rgba(22, 163, 74, 0.14)", "rgba(22, 163, 74, 0.35)"),
    "no_answer": ("#475569", "rgba(100, 116, 139, 0.14)", "rgba(100, 116, 139, 0.35)"),
    "declined": ("#b91c1c", "rgba(220, 38, 38, 0.12)", "rgba(220, 38, 38, 0.32)"),
    "wrong_dates": ("#b91c1c", "rgba(220, 38, 38, 0.12)", "rgba(220, 38, 38, 0.32)"),
    "busy_injury": ("#991b1b", "rgba(220, 38, 38, 0.12)", "rgba(220, 38, 38, 0.32)"),
}


def _crm_status_badge_html(status: str, label: str) -> str:
    """Сформировать HTML-бейдж CRM-статуса для списка и карточки клиента."""
    if not status or not label:
        return cast(
            str,
            mark_safe(
                '<span style="color:var(--body-quiet-color,#656d76);font-size:12px;">—</span>'
            ),
        )
    fg, bg, border = _CRM_STATUS_TONES.get(
        status, ("#334155", "rgba(100,116,139,0.12)", "rgba(100,116,139,0.3)")
    )
    return cast(
        str,
        format_html(
            '<span style="display:inline-flex;align-items:center;padding:2px 8px;'
            "border-radius:999px;font-size:12px;font-weight:600;white-space:nowrap;"
            'color:{};background:{};border:1px solid {};">{}</span>',
            fg,
            bg,
            border,
            label,
        ),
    )


class CRMOutreachStatusFilter(admin.SimpleListFilter):
    """Фильтр клиентов CRM по наличию определённого статуса в турнирах."""

    title = "Статус в турнирах"
    parameter_name = "crm_status"

    def lookups(
        self, request: HttpRequest, model_admin: admin.ModelAdmin
    ) -> list[tuple[str, str]]:
        from apps.tournaments.models import TournamentOutreachStatus

        return list(TournamentOutreachStatus.choices)

    def queryset(
        self, request: HttpRequest, queryset: QuerySet[PlayerCRM]
    ) -> QuerySet[PlayerCRM]:
        value = self.value()
        if not value:
            return queryset
        return queryset.filter(tournament_outreach_records__status=value).distinct()


class CRMCallbackFilter(admin.SimpleListFilter):
    """Фильтр клиентов CRM по напоминаниям о перезвоне и наличию контактов."""

    title = "Перезвоны и контакты"
    parameter_name = "crm_activity"

    def lookups(
        self, request: HttpRequest, model_admin: admin.ModelAdmin
    ) -> list[tuple[str, str]]:
        return [
            ("due_today", "Перезвонить сегодня"),
            ("overdue", "Просроченные перезвоны"),
            ("upcoming", "Все запланированные перезвоны"),
            ("contacted", "Были контакты по турнирам"),
            ("not_contacted", "Ещё не связывались"),
        ]

    def queryset(
        self, request: HttpRequest, queryset: QuerySet[PlayerCRM]
    ) -> QuerySet[PlayerCRM]:
        from apps.tournaments.models import TournamentOutreachStatus

        value = self.value()
        today = timezone.localdate()
        if value == "due_today":
            return queryset.filter(
                tournament_outreach_records__status=TournamentOutreachStatus.CALLBACK,
                tournament_outreach_records__callback_date=today,
            ).distinct()
        if value == "overdue":
            return queryset.filter(
                tournament_outreach_records__status=TournamentOutreachStatus.CALLBACK,
                tournament_outreach_records__callback_date__lt=today,
            ).distinct()
        if value == "upcoming":
            return queryset.filter(
                tournament_outreach_records__status=TournamentOutreachStatus.CALLBACK,
                tournament_outreach_records__callback_date__isnull=False,
            ).distinct()
        if value == "contacted":
            return queryset.filter(tournament_outreach_records__isnull=False).distinct()
        if value == "not_contacted":
            return queryset.filter(tournament_outreach_records__isnull=True)
        return queryset


@admin.register(PlayerCRM)
class PlayerCRMAdmin(admin.ModelAdmin):
    """Общая CRM-база клиентов со всей историей звонков, статусов и заметок по всем турнирам."""

    change_form_template = "admin/users/playercrm/change_form.html"
    list_display = (
        "crm_client_display",
        "crm_phone_display",
        "crm_calls_display",
        "crm_latest_status_display",
        "crm_next_callback_display",
        "crm_tournaments_display",
    )
    list_filter = (
        CRMCallbackFilter,
        CRMOutreachStatusFilter,
        "city",
        "skill_level",
        "gender",
    )
    search_fields = (
        "user__email",
        "user__first_name",
        "user__last_name",
        "user__phone",
        "city",
    )
    list_per_page = 30
    actions = None

    class Media:
        css = {"all": ("css/admin_player_crm.css",)}

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Клиенты создаются через регистрацию и раздел «Игроки»."""
        return False

    def has_delete_permission(
        self, request: HttpRequest, obj: PlayerCRM | None = None
    ) -> bool:
        """Удаление клиентов из CRM запрещено."""
        return False

    def get_queryset(self, request: HttpRequest) -> QuerySet[PlayerCRM]:
        """Аннотировать клиентов сводной статистикой CRM для быстрого списка."""
        from apps.tournaments.models import (
            TournamentOutreachActionType,
            TournamentOutreachStatus,
        )

        qs = (
            super()
            .get_queryset(request)
            .filter(is_bye=False)
            .select_related("user")
            .prefetch_related("tournament_outreach_records__tournament")
            .annotate(
                crm_calls_count=Count(
                    "outreach_logs",
                    filter=Q(
                        outreach_logs__action_type=TournamentOutreachActionType.CALL
                    ),
                    distinct=True,
                ),
                crm_last_called_at=Max("tournament_outreach_records__last_called_at"),
                crm_contacted_count=Count(
                    "tournament_outreach_records",
                    distinct=True,
                ),
                crm_played_count=Count("tournaments", distinct=True),
                crm_next_callback=Min(
                    "tournament_outreach_records__callback_date",
                    filter=Q(
                        tournament_outreach_records__status=TournamentOutreachStatus.CALLBACK,
                        tournament_outreach_records__callback_date__isnull=False,
                    ),
                ),
                crm_last_updated=Max("tournament_outreach_records__updated_at"),
            )
            .order_by(
                "-crm_last_updated",
                "-crm_last_called_at",
                "user__last_name",
                "user__first_name",
            )
        )
        return qs

    def get_search_results(
        self,
        request: HttpRequest,
        queryset: QuerySet[PlayerCRM],
        search_term: str,
    ) -> tuple[QuerySet[PlayerCRM], bool]:
        """Поиск по ФИО, email, городу и телефону с учётом регистра кириллицы."""
        if not search_term:
            return queryset, False
        tokens = [t for t in search_term.split() if t]
        if not tokens:
            return queryset, False

        combined_q = Q()
        for token in tokens:
            token_q = Q(user__email__icontains=token)
            for variant in _case_variants_for_cyrillic(token):
                token_q |= Q(user__last_name__contains=variant)
                token_q |= Q(user__first_name__contains=variant)
                token_q |= Q(city__contains=variant)
            phone_variants = _phone_variants_for_search(token)
            for variant in phone_variants:
                token_q |= Q(user__phone__contains=variant)
            combined_q &= token_q
        return queryset.filter(combined_q), False

    @admin.display(description="Клиент", ordering="user__last_name")
    def crm_client_display(self, obj: PlayerCRM) -> str:
        """ФИО, город и уровень силы клиента."""
        full_name = obj.user.get_full_name().strip() or obj.user.email
        meta_parts = [
            p
            for p in (
                obj.city,
                skill_with_ntrp(obj.skill_level) if obj.skill_level else "",
            )
            if p
        ]
        meta = " · ".join(meta_parts)
        if meta:
            return cast(
                str,
                format_html(
                    '<div><strong>{}</strong></div><div style="font-size:12px;color:var(--body-quiet-color,#656d76);">{}</div>',
                    full_name,
                    meta,
                ),
            )
        return cast(str, format_html("<strong>{}</strong>", full_name))

    @admin.display(description="Телефон")
    def crm_phone_display(self, obj: PlayerCRM) -> str:
        """Кликабельный телефон для быстрого звонка."""
        phone = (obj.user.phone or "").strip()
        tel = phone_to_tel_href(phone)
        if not tel:
            return cast(
                str,
                mark_safe(
                    '<span style="color:var(--body-quiet-color,#656d76);font-size:12px;">Не указан</span>'
                ),
            )
        return cast(
            str,
            format_html(
                '<a href="{}" style="font-weight:600;white-space:nowrap;">{}</a>',
                tel,
                phone,
            ),
        )

    @admin.display(description="Звонки", ordering="crm_last_called_at")
    def crm_calls_display(self, obj: PlayerCRM) -> str:
        """Количество звонков и дата последнего звонка."""
        calls_count = getattr(obj, "crm_calls_count", 0) or 0
        last_called = getattr(obj, "crm_last_called_at", None)
        if not calls_count and not last_called:
            return cast(
                str,
                mark_safe(
                    '<span style="color:var(--body-quiet-color,#656d76);font-size:12px;">Не звонили</span>'
                ),
            )
        date_str = (
            timezone.localtime(last_called).strftime("%d.%m.%Y") if last_called else "—"
        )
        return cast(
            str,
            format_html(
                '<div style="font-variant-numeric:tabular-nums;"><strong>{}</strong></div>'
                '<div style="font-size:11px;color:var(--body-quiet-color,#656d76);">посл.: {}</div>',
                f"{calls_count} зв." if calls_count else "Звонок",
                date_str,
            ),
        )

    @admin.display(description="Последний статус")
    def crm_latest_status_display(self, obj: PlayerCRM) -> str:
        """Последний установленный статус и турнир."""
        records = list(obj.tournament_outreach_records.all())
        if not records:
            return _crm_status_badge_html("", "")
        records.sort(key=lambda r: r.updated_at, reverse=True)
        latest = records[0]
        badge = _crm_status_badge_html(
            latest.status,
            latest.get_status_display() if latest.status else "Заметка / звонок",
        )
        return cast(
            str,
            format_html(
                '<div>{}</div><div style="font-size:11px;color:var(--body-quiet-color,#656d76);margin-top:2px;">{}</div>',
                mark_safe(badge),
                latest.tournament.name,
            ),
        )

    @admin.display(description="Перезвонить", ordering="crm_next_callback")
    def crm_next_callback_display(self, obj: PlayerCRM) -> str:
        """Дата ближайшего перезвона с цветовой индикацией просрочки."""
        cb_date = getattr(obj, "crm_next_callback", None)
        if not cb_date:
            return cast(
                str,
                mark_safe(
                    '<span style="color:var(--body-quiet-color,#656d76);font-size:12px;">—</span>'
                ),
            )
        today = timezone.localdate()
        formatted = cb_date.strftime("%d.%m.%Y")
        if cb_date < today:
            return cast(
                str,
                format_html(
                    '<span style="display:inline-flex;padding:2px 8px;border-radius:999px;'
                    'font-size:12px;font-weight:700;background:rgba(220,38,38,0.14);color:#b91c1c;">'
                    "Просрочен: {}</span>",
                    formatted,
                ),
            )
        if cb_date == today:
            return cast(
                str,
                format_html(
                    '<span style="display:inline-flex;padding:2px 8px;border-radius:999px;'
                    'font-size:12px;font-weight:700;background:rgba(234,88,12,0.16);color:#c2410c;">'
                    "Сегодня ({})</span>",
                    formatted,
                ),
            )
        return cast(
            str,
            format_html(
                '<span style="font-size:12px;font-weight:600;font-variant-numeric:tabular-nums;">{}</span>',
                formatted,
            ),
        )

    @admin.display(description="Турниры", ordering="crm_contacted_count")
    def crm_tournaments_display(self, obj: PlayerCRM) -> str:
        """Сколько турниров в проработке и в скольких участвовал."""
        contacted = getattr(obj, "crm_contacted_count", 0) or 0
        played = getattr(obj, "crm_played_count", 0) or 0
        return cast(
            str,
            format_html(
                '<span style="font-size:12px;font-variant-numeric:tabular-nums;">'
                "CRM: <strong>{}</strong> · Сыграл: <strong>{}</strong></span>",
                contacted,
                played,
            ),
        )

    def changeform_view(
        self,
        request: HttpRequest,
        object_id: str | None = None,
        form_url: str = "",
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        """Отобразить полную CRM-карточку клиента по всем турнирам."""
        from apps.tournaments.models import (
            TournamentOutreachActionType,
            TournamentOutreachLog,
            TournamentOutreachStatus,
            TournamentPlayerOutreach,
        )

        context = dict(extra_context or {})
        player = self.get_object(request, object_id) if object_id is not None else None
        if player is not None:
            records = list(
                TournamentPlayerOutreach.objects.filter(player=player)
                .select_related("tournament", "last_called_by", "updated_by")
                .order_by("-updated_at")
            )
            logs = list(
                TournamentOutreachLog.objects.filter(player=player)
                .select_related("tournament", "actor")
                .order_by("-created_at", "-id")
            )
            participated_ids = set(player.tournaments.values_list("pk", flat=True))
            today = timezone.localdate()

            tournament_cards = []
            for rec in records:
                cb_state = ""
                if (
                    rec.status == TournamentOutreachStatus.CALLBACK
                    and rec.callback_date
                ):
                    if rec.callback_date < today:
                        cb_state = "overdue"
                    elif rec.callback_date == today:
                        cb_state = "today"
                    else:
                        cb_state = "upcoming"
                tournament_cards.append(
                    {
                        "tournament_id": rec.tournament_id,
                        "tournament_name": rec.tournament.name,
                        "tournament_date": rec.tournament.start_date,
                        "tournament_url": reverse(
                            "admin:tournaments_tournament_change",
                            args=[rec.tournament_id],
                        ),
                        "is_participant": rec.tournament_id in participated_ids,
                        "status": rec.status,
                        "status_label": (
                            rec.get_status_display() if rec.status else "Без статуса"
                        ),
                        "callback_date": rec.callback_date,
                        "callback_state": cb_state,
                        "last_called_at": rec.last_called_at,
                        "last_called_by": (
                            (
                                rec.last_called_by.get_full_name().strip()
                                or rec.last_called_by.email
                            )
                            if rec.last_called_by
                            else ""
                        ),
                        "note": rec.note,
                        "updated_at": rec.updated_at,
                    }
                )

            timeline_items = []
            unique_tournaments: dict[int, str] = {}
            for log in logs:
                unique_tournaments[log.tournament_id] = log.tournament.name
                timeline_items.append(
                    {
                        "tournament_id": log.tournament_id,
                        "tournament_name": log.tournament.name,
                        "tournament_url": reverse(
                            "admin:tournaments_tournament_change",
                            args=[log.tournament_id],
                        ),
                        "action_type": log.action_type,
                        "action_label": log.get_action_type_display(),
                        "status_after": log.status_after,
                        "status_label": (
                            log.get_status_after_display() if log.status_after else ""
                        ),
                        "callback_date": log.callback_date,
                        "note": log.note,
                        "actor": (
                            (log.actor.get_full_name().strip() or log.actor.email)
                            if log.actor
                            else "Система"
                        ),
                        "created_at": log.created_at,
                    }
                )

            total_calls = sum(
                1
                for log in logs
                if log.action_type == TournamentOutreachActionType.CALL
            )
            active_callbacks = sum(
                1
                for rec in records
                if rec.status == TournamentOutreachStatus.CALLBACK
                and rec.callback_date is not None
            )
            phone = (player.user.phone or "").strip()
            context["crm"] = {
                "player": player,
                "full_name": player.user.get_full_name().strip() or player.user.email,
                "email": player.user.email,
                "phone": phone,
                "tel_href": phone_to_tel_href(phone),
                "city": player.city or "Город не указан",
                "skill_label": (
                    skill_with_ntrp(player.skill_level) if player.skill_level else "—"
                ),
                "telegram": player.telegram,
                "whatsapp": player.whatsapp,
                "player_admin_url": reverse(
                    "admin:users_player_change", args=[player.pk]
                ),
                "user_admin_url": reverse(
                    "admin:users_user_change", args=[player.user_id]
                ),
                "kpis": {
                    "tournaments_played": len(participated_ids),
                    "tournaments_contacted": len(records),
                    "total_calls": total_calls,
                    "active_callbacks": active_callbacks,
                },
                "tournament_cards": tournament_cards,
                "timeline_items": timeline_items,
                "timeline_tournaments": sorted(
                    unique_tournaments.items(), key=lambda pair: pair[1].lower()
                ),
            }
            context["show_save"] = False
            context["show_save_and_continue"] = False
            context["show_save_and_add_another"] = False
            context["show_delete"] = False
        return super().changeform_view(request, object_id, form_url, context)
