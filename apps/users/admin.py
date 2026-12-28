"""Конфигурация Django Admin для единого раздела «Игроки» и связанных моделей users."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Any, cast

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.utils import get_deleted_objects as admin_get_deleted_objects
from django.contrib.admin.views.main import ChangeList
from django.contrib.admin.widgets import FilteredSelectMultiple
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import Group, Permission
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, Max, Min, Q, QuerySet, Sum
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.urls import URLPattern, path, reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.safestring import mark_safe

from apps.core.countries import get_country_flag_emoji, get_country_name
from apps.core.sports import Sport
from apps.tournaments.postpayment import phone_to_tel_href

from .admin_ranking import SCORE_HELP, RankingScoreFormMixin
from .admin_services import (
    build_player_card_context,
    build_players_changelist_summary,
    get_unlinked_users_list,
)
from .models import (
    Notification,
    Player,
    PlayerCRM,
    PlayerSportProfile,
    SkillLevel,
    User,
)
from .skill_levels import skill_with_ntrp


def _case_variants_for_cyrillic(value: str) -> list[str]:
    """Сгенерировать варианты регистра для поиска по кириллице.

    Поиск выполняется через case-sensitive ``contains``, поэтому для
    регистронезависимости подставляем варианты ``lower/upper/title``.

    Args:
        value: Исходная строка токена поиска.

    Returns:
        Список уникальных вариантов, пригодных для ``__contains``.
    """
    variants = [value, value.lower(), value.upper(), value.title()]
    return list(dict.fromkeys(v for v in variants if v))


def _phone_variants_for_search(token: str) -> list[str]:
    """Нормализовать телефонный токен для поиска в ``User.phone``.

    Поддерживаются варианты ввода ``+79381138222``, ``79381138222``,
    ``89381138222`` и ``9381138222``.

    Args:
        token: Строка из поля поиска админки.

    Returns:
        Список вариантов, которые можно подставлять в ``__contains``.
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


def _cascade_deleted_objects_for_users(
    users: Sequence[User] | QuerySet[User],
    request: HttpRequest,
    admin_site: admin.AdminSite,
) -> tuple[list[Any], dict[str, int], set[str], list[Any]]:
    """Подготовить дерево каскадного удаления аккаунтов с правом суперпользователя.

    Запрет ручного удаления уведомлений и журналов не блокирует полное удаление
    аккаунта суперпользователем. Список последствий сохраняется на экране подтверждения.

    Args:
        users: Удаляемые пользователи.
        request: Запрос администратора.
        admin_site: Экземпляр ``AdminSite``.

    Returns:
        Кортеж ``(deleted_objects, model_count, perms_needed, protected)``.
    """
    deleted, model_count, perms_needed, protected = admin_get_deleted_objects(
        users, request, admin_site
    )
    if cast(User, request.user).is_superuser:
        perms_needed = set()
    return list(deleted), dict(model_count), set(perms_needed), list(protected)


PRIVILEGE_FIELDS = ("is_staff", "is_superuser", "groups", "user_permissions")
ACCOUNT_FIELDS = (
    "email",
    "first_name",
    "last_name",
    "phone",
    "email_verified",
    "is_active",
)


def _can_manage_account(editor: User | None, target: User) -> bool:
    """Проверить, может ли сотрудник менять аккаунт.

    Служебные аккаунты меняет только суперпользователь или сам владелец: иначе
    через смену email или пароля можно захватить чужой доступ в админку.

    Args:
        editor: Сотрудник, выполняющий действие.
        target: Изменяемый аккаунт.

    Returns:
        ``True``, если изменение разрешено.
    """
    if editor is None:
        return False
    if editor.is_superuser or editor.pk == target.pk:
        return True
    return not (target.is_staff or target.is_superuser)


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    """Служебная конфигурация UserAdmin.

    Скрыта из левого меню в пользу единого раздела «Игроки», но остаётся
    зарегистрированной для работы ``autocomplete_fields``, ``raw_id_fields``,
    смены пароля и редактирования редких системных аккаунтов без профиля ``Player``.
    """

    def get_model_perms(self, request: HttpRequest) -> dict[str, bool]:
        """Скрыть пункт «Пользователи» из навигации админки (объединён с «Игроки»).

        Args:
            request: Запрос администратора.

        Returns:
            Пустой словарь прав для меню.
        """
        return {}

    def get_deleted_objects(
        self, objs: Sequence[User] | QuerySet[User], request: HttpRequest
    ) -> tuple[list[Any], dict[str, int], set[str], list[Any]]:
        """Разрешить суперпользователю удалить аккаунт вместе с его историей."""
        return _cascade_deleted_objects_for_users(objs, request, self.admin_site)

    def changelist_view(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        """Перенаправить прямой вход в список пользователей в единый раздел «Игроки».

        Сохраняет штатную работу всплывающих окон ``raw_id_fields`` и POST-действий.
        """
        if (
            request.method == "GET"
            and "_popup" not in request.GET
            and "_to_field" not in request.GET
        ):
            return HttpResponseRedirect(reverse("admin:users_player_changelist"))
        return super().changelist_view(request, extra_context=extra_context)

    def change_view(
        self,
        request: HttpRequest,
        object_id: str,
        form_url: str = "",
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        """Перенаправить карточку пользователя в единую карточку игрока, если она есть."""
        if request.method == "GET" and "_popup" not in request.GET:
            player = Player.objects.filter(user_id=object_id).only("pk").first()
            if player is not None:
                return HttpResponseRedirect(
                    reverse("admin:users_player_change", args=[player.pk])
                )
        return super().change_view(
            request, object_id, form_url=form_url, extra_context=extra_context
        )

    def has_change_permission(
        self, request: HttpRequest, obj: User | None = None
    ) -> bool:
        """Запретить сотруднику менять чужие служебные аккаунты и их пароли."""
        allowed = bool(super().has_change_permission(request, obj))
        if obj is None:
            return allowed
        return allowed and _can_manage_account(cast(User, request.user), obj)

    def has_delete_permission(
        self, request: HttpRequest, obj: User | None = None
    ) -> bool:
        """Запретить сотруднику удалять чужие служебные аккаунты."""
        allowed = bool(super().has_delete_permission(request, obj))
        if obj is None:
            return allowed
        return allowed and _can_manage_account(cast(User, request.user), obj)

    def get_readonly_fields(
        self, request: HttpRequest, obj: User | None = None
    ) -> tuple[str, ...]:
        """Оставить назначение прав только суперпользователю."""
        fields = tuple(super().get_readonly_fields(request, obj))
        if cast(User, request.user).is_superuser:
            return fields
        return (*fields, *PRIVILEGE_FIELDS)

    def user_change_password(
        self, request: HttpRequest, id: str, form_url: str = ""
    ) -> HttpResponse:
        """После смены пароля вернуть администратора обратно в единую карточку игрока."""
        response = super().user_change_password(request, id, form_url=form_url)
        if isinstance(response, HttpResponseRedirect):
            player = Player.objects.filter(user_id=id).only("pk").first()
            if player is not None:
                return HttpResponseRedirect(
                    reverse("admin:users_player_change", args=[player.pk])
                )
        return response

    readonly_fields = (
        "last_seen_at",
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
        ("Даты", {"fields": ("last_seen_at", "last_login", "date_joined")}),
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
        """Выполнить поиск по email/ФИО/телефону с учётом регистра кириллицы."""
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
        """Показать сводку по юридическим согласиям пользователя."""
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
        """Показать сводку по текущей подписке пользователя."""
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
        """Показать сохранённые карты и статус автосписания."""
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
        """Показать агрегированную сводку и последние оплаты пользователя."""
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


# ---------------------------------------------------------------------------
# Единая форма и конфигурация раздела «Игроки» (User + Player в одном месте)
# ---------------------------------------------------------------------------


class PlayerAdminForm(RankingScoreFormMixin):
    """Единая форма редактирования и создания игрока вместе с аккаунтом User."""

    _current_user: User | None = None

    # Поля аккаунта User
    email = forms.EmailField(
        label="Email (логин для входа)",
        required=False,
        widget=forms.EmailInput(attrs={"placeholder": "name@example.com"}),
    )
    first_name = forms.CharField(
        label="Имя",
        max_length=150,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Имя игрока"}),
    )
    last_name = forms.CharField(
        label="Фамилия",
        max_length=150,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Фамилия игрока"}),
    )
    phone = forms.CharField(
        label="Телефон",
        max_length=20,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "+7 999 000 00 00"}),
    )
    email_verified = forms.BooleanField(
        label="Email подтверждён",
        required=False,
        initial=True,
        help_text="Если включено, игроку не нужно переходить по ссылке из письма подтверждения.",
    )
    is_active = forms.BooleanField(
        label="Аккаунт активен (разрешён вход)",
        required=False,
        initial=True,
        help_text="Выключите вместо удаления, чтобы временно закрыть игроку вход на платформу.",
    )
    is_staff = forms.BooleanField(
        label="Доступ в админ-панель (персонал)",
        required=False,
        initial=False,
        help_text="Разрешает пользователю входить в административную панель по выданным правам.",
    )
    is_superuser = forms.BooleanField(
        label="Суперпользователь (полные права)",
        required=False,
        initial=False,
        help_text="Даёт полный доступ ко всем разделам админки без ограничений.",
    )
    groups = forms.ModelMultipleChoiceField(
        queryset=Group.objects.all(),
        required=False,
        label="Группы прав",
        widget=FilteredSelectMultiple("группы", is_stacked=False),
        help_text="Назначает готовый набор прав сотруднику (например, модератор или тренер).",
    )
    user_permissions = forms.ModelMultipleChoiceField(
        queryset=Permission.objects.select_related("content_type").all(),
        required=False,
        label="Индивидуальные права",
        widget=FilteredSelectMultiple("права пользователя", is_stacked=False),
        help_text="Точечные права поверх групп (для обычных игроков оставляйте пустым).",
    )

    # Поля создания нового аккаунта (только на форме добавления)
    existing_user = forms.ModelChoiceField(
        queryset=User.objects.none(),
        required=False,
        label="Существующий системный аккаунт (необязательно)",
        help_text="Оставьте пустым для создания нового аккаунта или выберите уже созданный аккаунт без анкеты.",
    )
    password1 = forms.CharField(
        label="Пароль для входа",
        required=False,
        strip=False,
        widget=forms.PasswordInput(
            attrs={
                "autocomplete": "new-password",
                "placeholder": "Необязательно (можно сбросить по почте)",
            }
        ),
        help_text="Если оставить пустым, игрок сможет войти через соцсети или задать пароль через «Забыли пароль».",
    )
    password2 = forms.CharField(
        label="Повторите пароль",
        required=False,
        strip=False,
        widget=forms.PasswordInput(
            attrs={
                "autocomplete": "new-password",
                "placeholder": "Повторите пароль",
            }
        ),
    )

    # Понятные подписи игровых полей
    skill_level = forms.ChoiceField(
        choices=[(code, skill_with_ntrp(code)) for code, _ in SkillLevel.choices],
        label="Категория силы",
        required=True,
        help_text="Словесная ступень уровня игрока для допуска в турниры.",
    )

    class Meta:
        model = Player
        fields = (
            "avatar",
            "country",
            "city",
            "birth_date",
            "gender",
            "forehand",
            "bio",
            "telegram",
            "whatsapp",
            "max_contact",
            "skill_level",
            "ntrp_level",
            "total_points",
            "hidden_rating",
            "matches_played",
            "matches_won",
            "tennis_entry_level_set",
            "is_verified",
            "is_legend",
            "is_hidden_on_home",
            "has_ever_paid_subscription",
            "is_bye",
        )
        labels = {
            "ntrp_level": "Точный индекс силы (NTRP)",
            "total_points": "Рейтинг FAN (очки)",
            "hidden_rating": "Скрытый рейтинг",
            "matches_played": "Сыграно матчей",
            "matches_won": "Выиграно матчей",
            "tennis_entry_level_set": "Стартовый уровень зафиксирован",
            "is_verified": "Профиль проверен и подтверждён",
            "is_legend": "Статус «Легенда»",
            "is_hidden_on_home": "Скрыть из рейтинга на главной",
            "has_ever_paid_subscription": "Уже использовал первую подписку за 1 ₽",
            "is_bye": "Служебный игрок «Свободный круг (bye)»",
        }
        widgets = {
            "bio": forms.Textarea(
                attrs={
                    "rows": 3,
                    "placeholder": "Короткий рассказ игрока о себе, опыте и стиле игры…",
                }
            ),
            "telegram": forms.TextInput(attrs={"placeholder": "@username или ссылка"}),
            "whatsapp": forms.TextInput(attrs={"placeholder": "+79990000000"}),
            "max_contact": forms.TextInput(
                attrs={"placeholder": "Ссылка на профиль MAX или телефон"}
            ),
            "city": forms.TextInput(attrs={"placeholder": "Начните вводить город…"}),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Инициализировать форму значениями связанного пользователя и правами редактора."""
        super().__init__(*args, **kwargs)
        is_editing = bool(self.instance and self.instance.pk)
        editor = self._current_user
        can_manage_privileges = bool(editor and editor.is_superuser)

        if is_editing:
            account = self.instance.user
            self.fields["email"].initial = account.email or ""
            self.fields["first_name"].initial = account.first_name
            self.fields["last_name"].initial = account.last_name
            self.fields["phone"].initial = account.phone
            self.fields["email_verified"].initial = account.email_verified
            self.fields["is_active"].initial = account.is_active
            self.fields["is_staff"].initial = account.is_staff
            self.fields["is_superuser"].initial = account.is_superuser
            self.fields["groups"].initial = account.groups.all()
            self.fields["user_permissions"].initial = account.user_permissions.all()
            self.fields.pop("existing_user", None)
            self.fields.pop("password1", None)
            self.fields.pop("password2", None)
        else:
            available_users = User.objects.filter(player__isnull=True)
            if not can_manage_privileges:
                available_users = available_users.filter(
                    is_staff=False, is_superuser=False
                )
            self.fields["existing_user"].queryset = available_users.order_by("email")

        if is_editing and not _can_manage_account(editor, self.instance.user):
            for account_field in ACCOUNT_FIELDS:
                self.fields[account_field].disabled = True

        if not can_manage_privileges:
            for priv_field in PRIVILEGE_FIELDS:
                if priv_field in self.fields:
                    self.fields[priv_field].disabled = True

    def clean(self) -> dict[str, Any]:
        """Провалидировать уникальность email, пароль и защиту от самоблокировки."""
        cleaned_data = cast(dict[str, Any], super().clean())
        is_editing = bool(self.instance and self.instance.pk)
        existing_user = cast(User | None, cleaned_data.get("existing_user"))
        target_user: User | None = self.instance.user if is_editing else existing_user

        raw_email = (cleaned_data.get("email") or "").strip().lower()
        normalized_email: str | None = raw_email or None
        cleaned_data["email"] = normalized_email

        if not is_editing and existing_user is None and not normalized_email:
            self.add_error(
                "email",
                "Укажите email для нового игрока (или выберите существующий системный аккаунт).",
            )

        if normalized_email:
            conflict_qs = User.objects.filter(email__iexact=normalized_email)
            if target_user is not None:
                conflict_qs = conflict_qs.exclude(pk=target_user.pk)
            if conflict_qs.exists():
                self.add_error(
                    "email",
                    "Аккаунт с таким email уже существует в базе.",
                )

        if not is_editing and existing_user is None:
            pw1 = cleaned_data.get("password1") or ""
            pw2 = cleaned_data.get("password2") or ""
            if pw1 or pw2:
                if pw1 != pw2:
                    self.add_error("password2", "Пароли не совпадают.")
                else:
                    try:
                        validate_password(pw1)
                    except ValidationError as exc:
                        self.add_error("password1", exc)

        editor = self._current_user
        if (
            target_user is not None
            and editor is not None
            and target_user.pk == editor.pk
        ):
            if not cleaned_data.get("is_active", True):
                self.add_error(
                    "is_active",
                    "Нельзя заблокировать собственный аккаунт, под которым вы вошли в админку.",
                )
            if not cleaned_data.get("is_staff", True):
                self.add_error(
                    "is_staff",
                    "Нельзя снять доступ в админ-панель у собственного аккаунта.",
                )
            if editor.is_superuser and not cleaned_data.get("is_superuser", True):
                self.add_error(
                    "is_superuser",
                    "Нельзя снять права суперпользователя у собственного аккаунта.",
                )

        return cleaned_data


class PlayerSportProfileInlineForm(RankingScoreFormMixin):
    """Форма дополнительных видов спорта (Падел и др.) без дублирования Тенниса."""

    class Meta:
        model = PlayerSportProfile
        fields = (
            "sport",
            "skill_level",
            "ntrp_level",
            "total_points",
            "hidden_rating",
            "matches_played",
            "matches_won",
            "entry_level_set",
        )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Оставить в списке выбора только дополнительные виды спорта (не Теннис)."""
        super().__init__(*args, **kwargs)
        # В таблице подсказка общая для колонки, цифры одного игрока не подходят.
        self.fields["ranking_score"].help_text = SCORE_HELP
        non_tennis_choices = [
            (code, label) for code, label in Sport.choices if code != Sport.TENNIS
        ]
        if non_tennis_choices and "sport" in self.fields:
            self.fields["sport"].choices = non_tennis_choices
            if not self.instance.pk:
                self.fields["sport"].initial = non_tennis_choices[0][0]


class PlayerSportProfileInline(admin.TabularInline):
    """Дополнительные спортивные профили игрока (Падел)."""

    model = PlayerSportProfile
    form = PlayerSportProfileInlineForm
    extra = 0
    verbose_name = "Дополнительный вид спорта"
    verbose_name_plural = "Дополнительные виды спорта (Падел)"
    fields = (
        "sport",
        "skill_level",
        "ntrp_level",
        "total_points",
        "hidden_rating",
        "matches_played",
        "matches_won",
        "ranking_score",
        "entry_level_set",
    )

    def get_queryset(self, request: HttpRequest) -> QuerySet[PlayerSportProfile]:
        """Исключить зеркальный профиль Тенниса, редактируемый прямо в карточке игрока."""
        return super().get_queryset(request).exclude(sport=Sport.TENNIS)


class PlayerCountryUsedFilter(admin.SimpleListFilter):
    """Фильтр стран, показывающий только страны, которые реально есть у игроков."""

    title = "Страна"
    parameter_name = "country_used"

    def lookups(
        self, request: HttpRequest, model_admin: admin.ModelAdmin
    ) -> list[tuple[str, str]]:
        """Собрать компактный список реально используемых стран с флагами."""
        codes = (
            Player.objects.exclude(country="")
            .values_list("country", flat=True)
            .distinct()
        )
        items: list[tuple[str, str]] = []
        for code in sorted(set(codes)):
            flag = get_country_flag_emoji(code)
            name = get_country_name(code)
            label = f"{flag} {name}".strip() if flag else name
            items.append((code, label))
        return items

    def queryset(
        self, request: HttpRequest, queryset: QuerySet[Player]
    ) -> QuerySet[Player]:
        """Отфильтровать игроков по выбранному коду страны."""
        value = self.value()
        if not value:
            return queryset
        return queryset.filter(country=value)


class PlayerAccountRoleFilter(admin.SimpleListFilter):
    """Фильтр игроков по состоянию аккаунта, ролям и подтверждению почты."""

    title = "Аккаунт и доступ"
    parameter_name = "account_role"

    def lookups(
        self, request: HttpRequest, model_admin: admin.ModelAdmin
    ) -> list[tuple[str, str]]:
        """Вернуть варианты фильтрации по аккаунту User."""
        return [
            ("active", "Активные аккаунты"),
            ("blocked", "Вход заблокирован"),
            ("staff", "Персонал и администраторы"),
            ("superuser", "Суперпользователи"),
            ("unverified_email", "Email не подтверждён"),
        ]

    def queryset(
        self, request: HttpRequest, queryset: QuerySet[Player]
    ) -> QuerySet[Player]:
        """Применить фильтр к связанной модели User."""
        val = self.value()
        if val == "active":
            return queryset.filter(user__is_active=True)
        if val == "blocked":
            return queryset.filter(user__is_active=False)
        if val == "staff":
            return queryset.filter(user__is_staff=True)
        if val == "superuser":
            return queryset.filter(user__is_superuser=True)
        if val == "unverified_email":
            return queryset.filter(user__email_verified=False)
        return queryset


class PlayerSubscriptionStatusFilter(admin.SimpleListFilter):
    """Фильтр игроков по наличию платной подписки и балансу FT."""

    title = "Подписка и FT"
    parameter_name = "sub_state"

    def lookups(
        self, request: HttpRequest, model_admin: admin.ModelAdmin
    ) -> list[tuple[str, str]]:
        """Варианты фильтрации по подписке."""
        return [
            ("paid", "Активная платная подписка"),
            ("free", "Бесплатный тариф / без подписки"),
            ("has_ft", "Есть баланс FT (> 0)"),
        ]

    def queryset(
        self, request: HttpRequest, queryset: QuerySet[Player]
    ) -> QuerySet[Player]:
        """Применить фильтр по подписке пользователя."""
        val = self.value()
        now = timezone.now()
        paid_q = (
            Q(user__subscription__is_active=True)
            & ~Q(user__subscription__tier__name="free")
            & (
                Q(user__subscription__end_date__isnull=True)
                | Q(user__subscription__end_date__gt=now)
            )
        )
        if val == "paid":
            return queryset.filter(paid_q)
        if val == "free":
            return queryset.exclude(paid_q)
        if val == "has_ft":
            return queryset.filter(user__subscription__fancoin_balance__gt=0)
        return queryset


class PlayerChangeList(ChangeList):
    """Список игроков с поддержкой служебного параметра просмотра системных аккаунтов."""

    def get_filters_params(
        self, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Исключить ``unlinked_accounts`` из ORM-фильтров таблицы ``Player``."""
        lookup_params = dict(super().get_filters_params(params))
        lookup_params.pop("unlinked_accounts", None)
        return lookup_params


@admin.register(Player)
class PlayerAdmin(admin.ModelAdmin):
    """Единый раздел управления игроками и их аккаунтами в Django Admin."""

    form = PlayerAdminForm
    inlines = (PlayerSportProfileInline,)
    change_list_template = "admin/users/player/change_list.html"
    change_form_template = "admin/users/player/change_form.html"
    ordering = ("-created_at",)
    list_per_page = 40

    def get_changelist(self, request: HttpRequest, **kwargs: Any) -> type[ChangeList]:
        """Вернуть кастомный ChangeList, игнорирующий служебный параметр среза."""
        return PlayerChangeList

    class Media:
        """Подключить автодополнение городов, контроль несохранённых правок и стили."""

        js = ("js/city_autocomplete.js", "admin/js/users_player_admin.js")
        css = {"all": ("admin/css/users_player_admin.css",)}

    list_display = (
        "player_identity_col",
        "contacts_col",
        "location_col",
        "strength_col",
        "matches_col",
        "subscription_col",
        "is_verified",
        "activity_col",
    )
    list_display_links = ("player_identity_col",)
    list_editable = ("is_verified",)
    list_filter = (
        "is_verified",
        PlayerAccountRoleFilter,
        PlayerSubscriptionStatusFilter,
        "skill_level",
        "gender",
        PlayerCountryUsedFilter,
        "forehand",
        "is_legend",
        "is_hidden_on_home",
        "is_bye",
    )
    search_fields = (
        "user__email",
        "user__first_name",
        "user__last_name",
        "user__phone",
        "city",
        "telegram",
        "whatsapp",
    )
    actions = (
        "action_verify_players",
        "action_unverify_players",
        "action_activate_accounts",
        "action_block_accounts",
        "action_hide_on_home",
        "action_show_on_home",
    )

    def get_queryset(self, request: HttpRequest) -> QuerySet[Player]:
        """Оптимизировать выборку связей User и подписки для быстрого списка."""
        return (
            super()
            .get_queryset(request)
            .select_related(
                "user",
                "user__subscription",
                "user__subscription__tier",
            )
        )

    def get_urls(self) -> list[URLPattern]:
        """Добавить служебный маршрут создания анкеты игрока для системного аккаунта."""
        urls = cast(list[URLPattern], super().get_urls())
        custom: list[URLPattern] = [
            path(
                "create-from-user/<int:user_id>/",
                self.admin_site.admin_view(self.create_player_from_user_view),
                name="users_player_create_from_user",
            ),
        ]
        return custom + urls

    def create_player_from_user_view(
        self, request: HttpRequest, user_id: int
    ) -> HttpResponse:
        """Создать профиль ``Player`` для существующего системного ``User`` в 1 клик."""
        if not self.has_add_permission(request):
            raise PermissionDenied
        if request.method != "POST":
            return HttpResponseRedirect(reverse("admin:users_player_changelist"))

        account = User.objects.filter(pk=user_id).first()
        if account is None:
            self.message_user(request, "Пользователь не найден.", level=messages.ERROR)
            return HttpResponseRedirect(reverse("admin:users_player_changelist"))

        player, created = Player.objects.get_or_create(user=account)
        if created:
            self.message_user(
                request,
                f"Анкета игрока создана для аккаунта {account.email or account.pk}.",
                level=messages.SUCCESS,
            )
        return HttpResponseRedirect(
            reverse("admin:users_player_change", args=[player.pk])
        )

    def get_form(
        self,
        request: HttpRequest,
        obj: Player | None = None,
        change: bool = False,
        **kwargs: Any,
    ) -> type[forms.ModelForm]:
        """Передать текущего администратора в форму для проверки привилегий."""
        base_form = super().get_form(request, obj=obj, change=change, **kwargs)
        current_user = cast(User, request.user)

        class RequestAwarePlayerAdminForm(base_form):  # type: ignore[valid-type,misc]
            _current_user = current_user

        return RequestAwarePlayerAdminForm

    def save_model(
        self,
        request: HttpRequest,
        obj: Player,
        form: forms.ModelForm,
        change: bool,
    ) -> None:
        """Атомарно сохранить данные аккаунта ``User`` и анкеты ``Player``."""
        cd = form.cleaned_data
        if "email" not in cd:
            # Форма списка содержит только «Подтверждён»: данные аккаунта не трогаем.
            super().save_model(request, obj, form, change)
            return
        editor = cast(User, request.user)

        with transaction.atomic():
            if change:
                account = obj.user
                account.email = cd.get("email")
                account.first_name = cd.get("first_name") or ""
                account.last_name = cd.get("last_name") or ""
                account.phone = cd.get("phone") or ""
                account.email_verified = bool(cd.get("email_verified"))
                account.is_active = bool(cd.get("is_active"))
                if editor.is_superuser:
                    account.is_staff = bool(cd.get("is_staff"))
                    account.is_superuser = bool(cd.get("is_superuser"))
                account.save()
            else:
                existing_user = cast(User | None, cd.get("existing_user"))
                if existing_user is not None:
                    account = existing_user
                    if cd.get("email") is not None:
                        account.email = cd.get("email")
                    if cd.get("first_name"):
                        account.first_name = cd["first_name"]
                    if cd.get("last_name"):
                        account.last_name = cd["last_name"]
                    if cd.get("phone"):
                        account.phone = cd["phone"]
                    account.email_verified = bool(cd.get("email_verified"))
                    account.is_active = bool(cd.get("is_active"))
                    if editor.is_superuser:
                        account.is_staff = bool(cd.get("is_staff"))
                        account.is_superuser = bool(cd.get("is_superuser"))
                    account.save()
                else:
                    account = User(
                        email=cd.get("email"),
                        first_name=cd.get("first_name") or "",
                        last_name=cd.get("last_name") or "",
                        phone=cd.get("phone") or "",
                        email_verified=bool(cd.get("email_verified")),
                        is_active=bool(cd.get("is_active")),
                        is_staff=(
                            bool(cd.get("is_staff")) if editor.is_superuser else False
                        ),
                        is_superuser=(
                            bool(cd.get("is_superuser"))
                            if editor.is_superuser
                            else False
                        ),
                    )
                    pw1 = cd.get("password1") or ""
                    if pw1:
                        account.set_password(pw1)
                    else:
                        account.set_unusable_password()
                    account.save()
                obj.user = account

            if editor.is_superuser:
                account.groups.set(cd.get("groups") or [])
                account.user_permissions.set(cd.get("user_permissions") or [])

            super().save_model(request, obj, form, change)

    def _safe_unsaved_redirect(
        self, request: HttpRequest
    ) -> HttpResponseRedirect | None:
        """Вернуть безопасный редирект после «Сохранить и перейти» в окне подтверждения."""
        target = (request.POST.get("_unsaved_redirect_to") or "").strip()
        if not target:
            return None
        if url_has_allowed_host_and_scheme(
            target,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return HttpResponseRedirect(target)
        return None

    def response_add(
        self,
        request: HttpRequest,
        obj: Player,
        post_url_continue: str | None = None,
    ) -> HttpResponse:
        """После создания игрока перейти по целевой ссылке, если выбран выход с сохранением."""
        response = super().response_add(request, obj, post_url_continue)
        custom_redirect = self._safe_unsaved_redirect(request)
        return custom_redirect if custom_redirect is not None else response

    def response_change(
        self,
        request: HttpRequest,
        obj: Player,
    ) -> HttpResponse:
        """После сохранения карточки игрока перейти по целевой ссылке, если выбран выход с сохранением."""
        response = super().response_change(request, obj)
        custom_redirect = self._safe_unsaved_redirect(request)
        return custom_redirect if custom_redirect is not None else response

    def get_deleted_objects(
        self, objs: Sequence[Player] | QuerySet[Player], request: HttpRequest
    ) -> tuple[list[Any], dict[str, int], set[str], list[Any]]:
        """Показать полное каскадное удаление аккаунта ``User`` вместе с ``Player``."""
        user_ids = [item.user_id for item in objs]
        users = User.objects.filter(pk__in=user_ids)
        return _cascade_deleted_objects_for_users(users, request, self.admin_site)

    def delete_model(self, request: HttpRequest, obj: Player) -> None:
        """Удалить весь аккаунт пользователя вместе с профилем игрока без осиротевших записей."""
        if obj.user_id == request.user.pk:
            self.message_user(
                request,
                "Нельзя удалить собственный аккаунт администратора.",
                level=messages.ERROR,
            )
            return
        obj.user.delete()

    def delete_queryset(self, request: HttpRequest, queryset: QuerySet[Player]) -> None:
        """Массово удалить выбранные аккаунты и анкеты игроков, защищая текущий аккаунт."""
        user_ids = list(
            queryset.exclude(user_id=request.user.pk).values_list("user_id", flat=True)
        )
        if user_ids:
            User.objects.filter(pk__in=user_ids).delete()

    def changelist_view(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        """Передать KPI-сводку и список системных аккаунтов в шаблон списка игроков."""
        context = dict(extra_context or {})
        summary = build_players_changelist_summary()
        scope = request.GET.get("unlinked_accounts") == "1"
        context["players_summary"] = summary
        context["show_unlinked_accounts"] = scope
        if scope:
            context["unlinked_users"] = get_unlinked_users_list()
        context["crm_changelist_url"] = reverse("admin:users_playercrm_changelist")
        return super().changelist_view(request, extra_context=context)

    def render_change_form(
        self,
        request: HttpRequest,
        context: dict[str, Any],
        add: bool = False,
        change: bool = False,
        form_url: str = "",
        obj: Player | None = None,
    ) -> HttpResponse:
        """Обогатить карточку игрока сводкой аккаунта, подписок, оплат, матчей и тестов."""
        editor = cast(User, request.user)
        context["can_manage_privileges"] = bool(editor.is_superuser)
        if obj is not None and obj.pk:
            context["pcard"] = build_player_card_context(obj)
        else:
            context["unlinked_users_count"] = User.objects.filter(
                player__isnull=True
            ).count()
        return super().render_change_form(
            request, context, add=add, change=change, form_url=form_url, obj=obj
        )

    def get_search_results(
        self,
        request: HttpRequest,
        queryset: QuerySet[Player],
        search_term: str,
    ) -> tuple[QuerySet[Player], bool]:
        """Поиск по ФИО, email, телефону, городу и мессенджерам с учётом кириллицы."""
        if not search_term:
            return queryset, False

        tokens = [t for t in search_term.split() if t]
        if not tokens:
            return queryset, False

        combined_q = Q()
        for token in tokens:
            token_q = (
                Q(user__email__icontains=token)
                | Q(telegram__icontains=token)
                | Q(whatsapp__icontains=token)
            )
            for variant in _case_variants_for_cyrillic(token):
                token_q |= Q(user__last_name__contains=variant)
                token_q |= Q(user__first_name__contains=variant)
                token_q |= Q(city__contains=variant)

            for phone_variant in _phone_variants_for_search(token):
                token_q |= Q(user__phone__contains=phone_variant)
                token_q |= Q(whatsapp__contains=phone_variant)

            combined_q &= token_q

        return queryset.filter(combined_q), False

    # ------------------------------------------------------------------
    # Колонки единого списка «Игроки»
    # ------------------------------------------------------------------

    @admin.display(description="Игрок и аккаунт", ordering="user__last_name")
    def player_identity_col(self, obj: Player) -> str:
        """Компактная карточка игрока: аватар, ФИО, email и статусные бейджи."""
        user = obj.user
        full_name = (
            f"{user.last_name} {user.first_name}".strip()
            or user.email
            or f"Игрок #{obj.pk}"
        )
        email = user.email or "Без email"

        avatar_html: str
        avatar_url = ""
        if obj.avatar:
            try:
                avatar_url = obj.avatar.url
            except ValueError:
                avatar_url = ""
        if avatar_url:
            avatar_html = str(
                format_html(
                    '<img src="{}" alt="" class="upa-list-avatar" loading="lazy">',
                    avatar_url,
                )
            )
        else:
            initials = (
                f"{(user.last_name or '')[:1]}{(user.first_name or '')[:1]}".upper()
                or (email[:2].upper() if email else "ИГ")
            )
            avatar_html = str(
                format_html(
                    '<span class="upa-list-avatar upa-list-avatar--initials">{}</span>',
                    initials,
                )
            )

        badges: list[str] = []
        if user.is_superuser:
            badges.append(
                '<span class="upa-mini-badge upa-mini-badge--indigo">Суперадмин</span>'
            )
        elif user.is_staff:
            badges.append(
                '<span class="upa-mini-badge upa-mini-badge--indigo">Персонал</span>'
            )
        if not user.is_active:
            badges.append(
                '<span class="upa-mini-badge upa-mini-badge--danger">Заблокирован</span>'
            )
        if user.email and not user.email_verified:
            badges.append(
                '<span class="upa-mini-badge upa-mini-badge--warn">Почта не подтв.</span>'
            )
        if obj.is_legend:
            badges.append(
                '<span class="upa-mini-badge upa-mini-badge--gold">Легенда</span>'
            )
        if obj.is_hidden_on_home:
            badges.append(
                '<span class="upa-mini-badge upa-mini-badge--muted">Скрыт с главной</span>'
            )
        if obj.is_bye:
            badges.append(
                '<span class="upa-mini-badge upa-mini-badge--muted">Bye</span>'
            )

        badges_html = (
            f'<div class="upa-list-badges">{"".join(badges)}</div>' if badges else ""
        )
        return cast(
            str,
            format_html(
                '<div class="upa-list-identity">'
                "{}"
                '<div class="upa-list-identity__body">'
                '<div class="upa-list-identity__name">{}</div>'
                '<div class="upa-list-identity__sub">{}</div>'
                "{}"
                "</div>"
                "</div>",
                mark_safe(avatar_html),
                full_name,
                email,
                mark_safe(badges_html),
            ),
        )

    @admin.display(description="Контакты", ordering="user__phone")
    def contacts_col(self, obj: Player) -> str:
        """Телефон и быстрые индикаторы мессенджеров."""
        phone = (obj.user.phone or "").strip()
        tel = phone_to_tel_href(phone)
        channels: list[str] = []
        if obj.telegram:
            channels.append('<span class="upa-chan-chip">TG</span>')
        if obj.whatsapp:
            channels.append('<span class="upa-chan-chip">WA</span>')
        if obj.max_contact:
            channels.append('<span class="upa-chan-chip">MAX</span>')
        channels_html = (
            f'<div class="upa-chan-row">{"".join(channels)}</div>' if channels else ""
        )
        if tel:
            phone_html = str(
                format_html(
                    '<a href="{}" class="upa-phone-link" onclick="event.stopPropagation();">{}</a>',
                    tel,
                    phone,
                )
            )
        elif phone:
            phone_html = str(format_html("<span>{}</span>", phone))
        else:
            phone_html = '<span class="upa-quiet">Нет телефона</span>'
        return cast(
            str,
            format_html("{}{}", mark_safe(phone_html), mark_safe(channels_html)),
        )

    @admin.display(description="Локация", ordering="city")
    def location_col(self, obj: Player) -> str:
        """Флаг страны и населённый пункт в одной аккуратной ячейке."""
        flag = obj.country_flag_emoji
        country = obj.country_display_name
        city = (obj.city or "").strip()
        if city:
            return cast(
                str,
                format_html(
                    '<div class="upa-loc-city">{} {}</div>'
                    '<div class="upa-loc-sub">{}</div>',
                    flag,
                    city,
                    country,
                ),
            )
        return cast(
            str,
            format_html(
                '<div class="upa-loc-city">{} {}</div>'
                '<div class="upa-quiet">Город не указан</div>',
                flag,
                country,
            ),
        )

    @admin.display(description="Сила и FAN", ordering="-total_points")
    def strength_col(self, obj: Player) -> str:
        """Понятное отображение категории, числового NTRP и очков FAN без дублей."""
        skill_title = obj.get_skill_level_display() if obj.skill_level else "—"
        return cast(
            str,
            format_html(
                '<div class="upa-strength-top">'
                '<span class="upa-ntrp-pill">NTRP {}</span>'
                '<strong class="upa-fan-pts">{} FAN</strong>'
                "</div>"
                '<div class="upa-loc-sub">{}</div>',
                f"{obj.ntrp_level:.2f}",
                f"{obj.total_points:.0f}",
                skill_title,
            ),
        )

    @admin.display(description="Матчи", ordering="-matches_played")
    def matches_col(self, obj: Player) -> str:
        """Сыгранные матчи, победы и процент побед."""
        if not obj.matches_played:
            return cast(str, mark_safe('<span class="upa-quiet">0 матчей</span>'))
        return cast(
            str,
            format_html(
                '<div class="upa-tabular"><strong>{}</strong> игр · <strong>{}</strong> поб.</div>'
                '<div class="upa-loc-sub">Винрейт {}%</div>',
                obj.matches_played,
                obj.matches_won,
                obj.win_rate,
            ),
        )

    @admin.display(description="Подписка")
    def subscription_col(self, obj: Player) -> str:
        """Текущий тариф подписки и баланс FT."""
        try:
            sub = obj.user.subscription
        except Exception:
            sub = None

        if sub is None:
            return cast(str, mark_safe('<span class="upa-quiet">Бесплатный</span>'))

        tier_label = sub.tier.get_name_display()
        is_paid = not getattr(sub.tier, "is_free_tier", sub.tier.name == "free")
        is_valid = bool(sub.is_valid()) if hasattr(sub, "is_valid") else sub.is_active
        ft_html = (
            str(
                format_html(
                    '<div class="upa-loc-sub">Баланс: {} FT</div>',
                    sub.fancoin_balance,
                )
            )
            if sub.fancoin_balance
            else ""
        )
        tone = (
            "upa-mini-badge--ok" if (is_paid and is_valid) else "upa-mini-badge--muted"
        )
        return cast(
            str,
            format_html(
                '<span class="upa-mini-badge {}">{}</span>{}',
                tone,
                tier_label,
                mark_safe(ft_html),
            ),
        )

    @admin.display(description="Активность", ordering="-user__last_seen_at")
    def activity_col(self, obj: Player) -> str:
        """Дата регистрации на платформе и реального последнего визита на сайт."""
        reg_str = timezone.localtime(obj.joined_platform_at).strftime("%d.%m.%Y")
        last_seen = obj.user.effective_last_seen_at
        if last_seen is None:
            seen_html = '<div class="upa-loc-sub">ещё не заходил</div>'
        elif obj.is_online_now:
            seen_time = timezone.localtime(last_seen).strftime("%d.%m.%Y %H:%M")
            seen_html = str(
                format_html(
                    '<div class="upa-loc-sub upa-loc-sub--online">'
                    '<span class="upa-online-dot" aria-hidden="true"></span> '
                    "был {}</div>",
                    seen_time,
                )
            )
        else:
            seen_time = timezone.localtime(last_seen).strftime("%d.%m.%Y %H:%M")
            seen_html = str(
                format_html('<div class="upa-loc-sub">был {}</div>', seen_time)
            )
        return cast(
            str,
            format_html(
                '<div class="upa-tabular">На платформе с {}</div>{}',
                reg_str,
                mark_safe(seen_html),
            ),
        )

    # ------------------------------------------------------------------
    # Массовые действия в списке «Игроки»
    # ------------------------------------------------------------------

    def _manageable_accounts(
        self, request: HttpRequest, queryset: QuerySet[Player]
    ) -> QuerySet[User]:
        """Вернуть аккаунты выбранных игроков, доступные сотруднику для изменения."""
        user_ids = list(queryset.values_list("user_id", flat=True))
        accounts = User.objects.filter(pk__in=user_ids)
        if cast(User, request.user).is_superuser:
            return accounts
        return accounts.filter(is_staff=False, is_superuser=False)

    @admin.action(description="Подтвердить выбранных игроков", permissions=["change"])
    def action_verify_players(
        self, request: HttpRequest, queryset: QuerySet[Player]
    ) -> None:
        """Массово установить ``is_verified=True``."""
        updated = queryset.update(is_verified=True)
        self.message_user(request, f"Подтверждено игроков: {updated}.")

    @admin.action(
        description="Снять подтверждение у выбранных игроков", permissions=["change"]
    )
    def action_unverify_players(
        self, request: HttpRequest, queryset: QuerySet[Player]
    ) -> None:
        """Массово установить ``is_verified=False``."""
        updated = queryset.update(is_verified=False)
        self.message_user(request, f"Снято подтверждение у игроков: {updated}.")

    @admin.action(
        description="Разблокировать вход на сайт (активировать аккаунты)",
        permissions=["change"],
    )
    def action_activate_accounts(
        self, request: HttpRequest, queryset: QuerySet[Player]
    ) -> None:
        """Массово активировать связанные аккаунты ``User``."""
        updated = self._manageable_accounts(request, queryset).update(is_active=True)
        self.message_user(request, f"Разблокировано аккаунтов: {updated}.")

    @admin.action(
        description="Заблокировать вход на сайт (без удаления истории)",
        permissions=["change"],
    )
    def action_block_accounts(
        self, request: HttpRequest, queryset: QuerySet[Player]
    ) -> None:
        """Массово деактивировать выбранные аккаунты, кроме текущего администратора."""
        accounts = self._manageable_accounts(request, queryset)
        updated = accounts.exclude(pk=request.user.pk).update(is_active=False)
        self.message_user(request, f"Заблокировано аккаунтов: {updated}.")

    @admin.action(
        description="Скрыть из блока рейтинга на главной", permissions=["change"]
    )
    def action_hide_on_home(
        self, request: HttpRequest, queryset: QuerySet[Player]
    ) -> None:
        """Массово установить ``is_hidden_on_home=True``."""
        updated = queryset.update(is_hidden_on_home=True)
        self.message_user(request, f"Скрыто с главной страницы: {updated}.")

    @admin.action(
        description="Вернуть отображение в рейтинге на главной", permissions=["change"]
    )
    def action_show_on_home(
        self, request: HttpRequest, queryset: QuerySet[Player]
    ) -> None:
        """Массово установить ``is_hidden_on_home=False``."""
        updated = queryset.update(is_hidden_on_home=False)
        self.message_user(request, f"Возвращено на главную страницу: {updated}.")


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
        """Направляет ручную отправку в центр с проверкой каналов и аудитории."""
        return False

    def has_change_permission(
        self, request: HttpRequest, obj: Notification | None = None
    ) -> bool:
        """Не позволяет подменить получателя или содержимое истории."""
        return False

    def has_delete_permission(
        self, request: HttpRequest, obj: Notification | None = None
    ) -> bool:
        """Сохраняет историю независимо от настроек доставки."""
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
        """Вернуть статусы прозвона турниров."""
        from apps.tournaments.models import TournamentOutreachStatus

        return [(code, str(label)) for code, label in TournamentOutreachStatus.choices]

    def queryset(
        self, request: HttpRequest, queryset: QuerySet[PlayerCRM]
    ) -> QuerySet[PlayerCRM]:
        """Отфильтровать клиентов по статусу прозвона."""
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
        """Вернуть варианты активности CRM."""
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
        """Отфильтровать клиентов по дате перезвона и наличию контактов."""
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
            player_url = reverse("admin:users_player_change", args=[player.pk])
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
                "player_admin_url": player_url,
                "user_admin_url": player_url,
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
