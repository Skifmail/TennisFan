"""Настройки админки турниров, участников и финансовой истории."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import Any, cast
from urllib.parse import urlencode

from django import forms
from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, QuerySet
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import path, reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.html import format_html, format_html_join
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.safestring import mark_safe
from django.views.decorators.http import require_POST

from apps.core.geo import city_uses_moscow_geo, geo_areas_client_payload
from apps.core.sports import Sport
from apps.tournaments.forms import TournamentFormatForm
from apps.users.models import Player, SkillLevel, User
from apps.users.skill_levels import skill_with_ntrp

from .cancel import (
    TournamentLifecycleError,
    cancel_tournament,
    extend_registration,
    reopen_tournament,
)
from .crm_service import (
    apply_pending_outreach_payload,
    clear_participating_status,
    log_participant_membership_changes,
    mark_players_participating,
    notify_players_added_by_admin,
    outreach_status_options,
    record_player_call,
    serialize_outreach,
    serialize_tournament_outreach_map,
    update_player_outreach,
)
from .entry_payment import RegistrationPaymentError, confirm_onsite_payment
from .fan import generate_bracket
from .models import (
    MANUAL_PAIRING_FORMATS_NOTE,
    HeadToHead,
    Match,
    MatchResultProposal,
    SeasonArchive,
    SeasonPoints,
    SeasonRating,
    SparringDeadlineExtension,
    Tournament,
    TournamentAllowedCategory,
    TournamentDuration,
    TournamentEntryRefundRequest,
    TournamentFormat,
    TournamentOnsitePayment,
    TournamentPhoto,
    TournamentPlayerResult,
    TournamentPostpaymentInvoice,
    TournamentRegistrationCoverage,
    TournamentStatus,
    TournamentTeam,
    TournamentVariant,
    TVDGroup,
    TVDGroupMember,
    TVDTournament,
)
from .olympic_consolation import generate_bracket as generate_olympic_bracket
from .platform_home import order_with_cancelled_last
from .postpayment import (
    ADMIN_CONFIRMABLE_PAYMENT_STATUSES,
    ADMIN_RESENDABLE_PAYMENT_STATUSES,
    ParticipantPaymentStatus,
    PaymentStatusTone,
    PostpaymentWindowError,
    admin_confirm_postpayment_participation,
    build_participant_payment_statuses,
    cancel_postpayment_window,
    finalize_postpayment_window,
    format_postpayment_open_summary,
    get_pending_postpayment_invoices,
    get_pending_postpayment_users,
    get_postpayment_progress,
    is_postpayment_decision_required,
    mark_postpayment_call,
    open_postpayment_window,
    phone_to_tel_href,
    resend_postpayment_payment_link,
    tournament_has_generated_matches,
    tournament_needs_fancoin_settlement,
    try_settle_pending_users_with_fancoin,
)
from .proposal_service import apply_proposal
from .round_robin import generate_bracket as generate_round_robin_bracket
from .tvd import (
    _assign_tvd_places_5_onwards,
)
from .tvd import (
    check_and_finalize as tvd_check_and_finalize,
)
from .tvd import (
    generate_groups as tvd_generate_groups,
)
from .tvd import (
    generate_playoffs as tvd_generate_playoffs,
)
from .utils import generate_tournament_with_start_date, generate_unique_tournament_slug

_PAYMENT_STATUS_TONE_STYLES: dict[PaymentStatusTone, str] = {
    "success": "color:#2da44e; font-weight:600;",
    "warning": "color:#bf8700; font-weight:600;",
    "danger": "color:#cf222e; font-weight:600;",
    "neutral": "color:#57606a;",
}


def _preserve_completion_notified_at(obj: Tournament) -> None:
    """Не дать устаревшей форме админки затереть timestamp рассылки.

    Args:
        obj: Турнир, который сейчас сохраняется.
    """
    if not obj.pk:
        return
    obj.completion_notified_at = (
        Tournament.objects.filter(pk=obj.pk)
        .values_list("completion_notified_at", flat=True)
        .first()
    )


def _schedule_completion_notify_if_status_completed(
    obj: Tournament,
    form: forms.ModelForm,
    change: bool,
) -> None:
    """После коммита разослать итоги, если админ перевёл турнир в COMPLETED.

    Args:
        obj: Сохранённый турнир.
        form: Форма админки.
        change: True, если это редактирование существующего объекта.
    """
    if not change:
        return
    if "status" not in getattr(form, "changed_data", []):
        return
    if obj.status != TournamentStatus.COMPLETED:
        return
    from .completion_notify import dispatch_completion_notify

    tournament_pk = obj.pk
    transaction.on_commit(
        lambda pk=tournament_pk: dispatch_completion_notify(pk),
    )


@admin.action(description="Подтвердить результат матча")
def accept_proposal_action(modeladmin, request, queryset):
    """Применить выбранные заявки к матчам (подтвердить от имени админа)."""
    count = 0
    for p in queryset.filter(status=Match.ProposalStatus.PENDING):
        match = p.match
        if match.status in (Match.MatchStatus.COMPLETED, Match.MatchStatus.WALKOVER):
            continue
        apply_proposal(p)
        count += 1
    if count:
        messages.success(request, f"Подтверждено заявок: {count}.")
    else:
        messages.warning(
            request, "Нет заявок для подтверждения (или матчи уже завершены)."
        )


def _report_postpayment_window_opened(
    request: HttpRequest,
    tournament: Tournament,
    *,
    force: bool = False,
) -> None:
    """Показать администратору итог открытия окна постоплаты.

    Args:
        request: HTTP-запрос админки.
        tournament (Tournament): Турнир.
        force (bool): Принудительно открыть окно даже при недоборе минимума.

    Returns:
        None: Сообщение добавляется во flash messages.
    """
    try:
        invoice_count, fancoin_settled = open_postpayment_window(
            tournament, force=force
        )
    except PostpaymentWindowError as exc:
        messages.error(request, f"{tournament.name}: {exc}")
        return
    summary = format_postpayment_open_summary(tournament, invoice_count)
    if fancoin_settled:
        messages.success(
            request,
            f"{tournament.name}: списано FT у {fancoin_settled} участников. {summary}",
        )
    if invoice_count:
        messages.info(
            request,
            f"{tournament.name}: запущено окно постоплаты. {summary}",
        )
    elif not fancoin_settled:
        messages.info(
            request,
            f"{tournament.name}: окно постоплаты — {summary}",
        )


@admin.action(description="Остановить активное окно постоплаты")
def cancel_postpayment_window_action(
    modeladmin: admin.ModelAdmin,
    request: HttpRequest,
    queryset: QuerySet[Tournament],
) -> None:
    """Остановить активные окна постоплаты выбранных турниров без отмены самих турниров."""
    stopped = 0
    for tournament in queryset:
        if tournament.postpayment_window_started_at is None:
            messages.info(
                request,
                f"{tournament.name}: окно постоплаты сейчас не открыто.",
            )
            continue
        try:
            cancelled_count = cancel_postpayment_window(
                tournament,
                notify_participants=True,
                reason="решение администратора",
            )
        except PostpaymentWindowError as exc:
            messages.error(request, f"{tournament.name}: {exc}")
            continue
        stopped += 1
        messages.success(
            request,
            f"{tournament.name}: окно постоплаты остановлено, отменено ожидающих счетов: {cancelled_count}.",
        )
    if stopped > 1:
        messages.success(request, f"Остановлено окон постоплаты: {stopped}.")


@admin.action(description="Отменить турнир (с возвратом FT и уведомлением)")
def cancel_tournament_admin_action(
    modeladmin: admin.ModelAdmin,
    request: HttpRequest,
    queryset: QuerySet[Tournament],
) -> None:
    """Корректно отменить выбранные турниры с возвратом FT и закрытием постоплаты."""
    for tournament in queryset:
        if tournament.status == TournamentStatus.CANCELLED:
            messages.info(request, f"{tournament.name}: уже отменён.")
            continue
        if tournament.status == TournamentStatus.COMPLETED:
            messages.warning(
                request, f"{tournament.name}: завершённый турнир нельзя отменить."
            )
            continue
        cancel_tournament(tournament)
        messages.success(
            request,
            f"{tournament.name}: турнир отменён, участникам отправлены уведомления.",
        )


@admin.action(description="Списать FT у участников с постоплатой")
def settle_postpayment_fancoin_action(modeladmin, request, queryset):
    """Проверить баланс FT и закрыть инвойсы без оплаты в рублях."""
    total = 0
    for tournament in queryset:
        if not tournament_needs_fancoin_settlement(tournament):
            messages.info(
                request,
                f"{tournament.name}: все участники уже покрыты (FT, ₽ или клубный слот).",
            )
            continue
        settled = try_settle_pending_users_with_fancoin(tournament)
        total += settled
        if settled:
            progress = get_postpayment_progress(tournament)
            messages.success(
                request,
                f"{tournament.name}: списано FT у {settled} участников. "
                f"Ожидают оплату в ₽: {progress['pending']}.",
            )
        else:
            pending_users = get_pending_postpayment_users(tournament)
            messages.warning(
                request,
                f"{tournament.name}: списание FT не выполнено для "
                f"{len(pending_users)} участников — проверьте активную подписку "
                f"и баланс (нужно минимум 3 FT).",
            )
    if total and queryset.count() > 1:
        messages.success(request, f"Всего списано FT у {total} участников.")


@admin.action(description="Сформировать сетку (одноэтапная)")
def generate_fan_bracket_action(modeladmin, request, queryset):
    for t in queryset:
        _admin_generate_bracket_after_postpayment(request, t, generate_bracket)


@admin.action(description="Сформировать сетку (олимпийская)")
def generate_olympic_bracket_action(modeladmin, request, queryset):
    for t in queryset:
        _admin_generate_bracket_after_postpayment(request, t, generate_olympic_bracket)


def _admin_generate_bracket_after_postpayment(
    request: HttpRequest,
    tournament: Tournament,
    generate_fn: Callable[[Tournament], tuple[bool, str]],
) -> bool:
    """Сформировать сетку с учётом окна постоплаты.

    Args:
        request: HTTP-запрос админки.
        tournament (Tournament): Турнир.
        generate_fn: Функция генерации сетки ``(tournament) -> (bool, str)``.

    Returns:
        bool: ``True``, если действие для турнира обработано (continue в цикле).
    """
    pending_users = get_pending_postpayment_users(tournament)
    if (
        tournament.allow_postpayment
        and tournament.postpayment_window_started_at is None
        and pending_users
    ):
        _report_postpayment_window_opened(request, tournament)
        return True
    if tournament.postpayment_window_started_at is not None:
        progress = get_postpayment_progress(tournament)
        decision_required = is_postpayment_decision_required(tournament)
        if bool(progress["completed"]) or not pending_users or decision_required:
            ok, msg = finalize_postpayment_window(
                tournament, allow_unpaid=decision_required
            )
            if ok:
                messages.success(request, f"{tournament.name}: {msg}")
            else:
                messages.warning(request, f"{tournament.name}: {msg}")
            return True
        messages.info(
            request,
            f"{tournament.name}: окно постоплаты открыто, "
            f"ожидают оплату {len(pending_users)} участников.",
        )
        return True
    if tournament.bracket_generated and not tournament_has_generated_matches(
        tournament
    ):
        if tournament.manual_pairing_has_started():
            return True
        tournament.bracket_generated = False
        tournament.save(update_fields=["bracket_generated", "updated_at"])
    ok, msg = generate_tournament_with_start_date(tournament, generate_fn)
    if ok:
        messages.success(request, f"{tournament.name}: {msg}")
    else:
        messages.warning(request, f"{tournament.name}: {msg}")
    return True


@admin.action(description="Сформировать сетку (круговой)")
def generate_round_robin_bracket_action(modeladmin, request, queryset):
    for t in queryset:
        _admin_generate_bracket_after_postpayment(
            request, t, generate_round_robin_bracket
        )


@admin.action(description="Сформировать группы")
def generate_tvd_groups_action(
    modeladmin: admin.ModelAdmin,
    request: HttpRequest,
    queryset: QuerySet[Tournament],
) -> None:
    """Сформировать группы, не обходя ожидание постоплаты."""
    for tournament in queryset.filter(format=TournamentFormat.WEEKEND_DAY):
        _admin_generate_bracket_after_postpayment(
            request, tournament, tvd_generate_groups
        )


@admin.action(description="Сформировать плей-офф")
def generate_tvd_playoffs_action(modeladmin, request, queryset):
    for t in queryset:
        ok, msg = tvd_generate_playoffs(t)
        if ok:
            messages.success(request, f"{t.name}: {msg}")
        else:
            messages.warning(request, f"{t.name}: {msg}")


@admin.action(description="Завершить турнир")
def finalize_tvd_action(modeladmin, request, queryset):
    for t in queryset:
        ok, msg = tvd_check_and_finalize(t)
        if ok:
            messages.success(request, f"{t.name}: {msg}")
        else:
            messages.warning(request, f"{t.name}: {msg}")


@admin.action(description="Дозаполнить итоги групп (места 5+)")
def backfill_tvd_standings_action(
    modeladmin: admin.ModelAdmin,
    request: HttpRequest,
    queryset: QuerySet[Tournament],
) -> None:
    """Дозаполнить итоги только завершённых турниров группового формата."""
    for t in queryset.filter(
        format=TournamentFormat.WEEKEND_DAY, status=TournamentStatus.COMPLETED
    ):
        _assign_tvd_places_5_onwards(t)
        messages.success(request, f"{t.name}: итоги дозаполнены (места 5+).")


class TournamentTeamInline(admin.TabularInline):
    model = TournamentTeam
    extra = 0
    raw_id_fields = ("player1", "player2")
    verbose_name = "Команда"
    verbose_name_plural = "Команды"
    classes = ("variant-doubles-only",)  # для JS: скрывать при варианте «Одиночный»


class TournamentPhotoInline(admin.TabularInline):
    """Фото с турнира для галереи: количество не ограничено, с подписями."""

    model = TournamentPhoto
    extra = 1
    fields = ("image", "caption", "is_winner_photo")


class ParticipantSelect(forms.SelectMultiple):
    """Передаёт в список участников город и контакт игрока."""

    class Media:
        js = ("js/admin_tournament_participants.js",)
        css = {"all": ("css/admin_tournament_participants.css",)}

    def create_option(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        option: dict[str, Any] = super().create_option(*args, **kwargs)
        player = getattr(option["value"], "instance", None)
        if player is not None:
            phone = player.user.phone.strip()
            option["attrs"].update(
                {
                    "data-city": player.city.strip(),
                    "data-phone": phone,
                    "data-tel": phone_to_tel_href(phone),
                }
            )
        return option


class TournamentAdminForm(TournamentFormatForm):
    """Форма турнира с полем «Допустимые категории» в виде чекбоксов (1–5)."""

    allowed_categories = forms.MultipleChoiceField(
        choices=SkillLevel.choices,
        widget=forms.CheckboxSelectMultiple,
        required=True,
        label="Допустимые категории участников",
        help_text="Отметьте от 1 до 5 категорий. Регистрироваться смогут только игроки с выбранными уровнями.",
    )

    class Media:
        js = ("js/tournament_moscow_geo.js", "js/tournament_duration_fields.js")

    class Meta:
        model = Tournament
        widgets = {"participants": ParticipantSelect(attrs={"data-player-picker": "1"})}
        fields = "__all__"
        exclude: tuple[str, ...] = ("is_one_day",)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if "participants" in self.fields:
            participants = self.fields["participants"]
            participants.queryset = participants.queryset.select_related("user")
            participants.help_text = ""
        if "format" in self.fields:
            details = mark_safe(
                str(self.fields["format"].help_text or "").replace("\n", "<br>")
            )
            self.fields["format"].help_text = format_html(
                "<strong>{}</strong><br><br>{}",
                MANUAL_PAIRING_FORMATS_NOTE,
                details,
            )
        if self.instance and self.instance.pk:
            self.fields["allowed_categories"].initial = list(
                self.instance.allowed_categories.values_list("category", flat=True)
            )
            for field, error in self.instance.get_calendar_errors().items():
                if field in self.fields:
                    self.fields[field].help_text = format_html(
                        "{} Существующее значение: {} При изменении других настроек дата будет сохранена.",
                        self.fields[field].help_text or "",
                        error,
                    )
        self.fields["slug"].help_text = (
            "Можно оставить пустым или ввести вручную. При совпадении с существующим "
            "турниром автоматически добавится суффикс -2, -3 и т.д."
        )
        if "city" in self.fields:
            self.fields["city"].widget.attrs["data-geo-city"] = "1"
        if "region" in self.fields:
            self.fields["region"].widget.attrs["data-geo-region"] = "1"
            self.fields["region"].help_text = (
                "Только Москва и область. Для других городов России поле скрывается — "
                "достаточно населённого пункта."
            )
        if "geo_area" in self.fields:
            self.fields["geo_area"].widget.attrs["data-geo-area"] = "1"
            self.fields["geo_area"].help_text = (
                "Район Москвы или город области для рекламных страниц. "
                "Для Санкт-Петербурга и остальных городов не используется."
            )
        start_after = False
        data = args[0] if args else kwargs.get("data")
        if data is not None:
            start_after = data.get("start_after_fill") in (True, "on", "True", "1")
        elif self.instance and getattr(self.instance, "start_after_fill", False):
            start_after = True
        if start_after:
            self.fields["start_date"].required = False
            self.fields["end_date"].required = False
            self.fields["registration_deadline"].required = False
        if "start_time" in self.fields:
            duration = (
                self.data.get("duration")
                if self.is_bound
                else self.initial.get("duration", self.instance.duration)
            )
            self.fields["start_time"].required = (
                duration == TournamentDuration.SINGLE_DAY
            )
            self.fields["start_time"].widget = forms.TimeInput(
                attrs={"type": "time"}, format="%H:%M"
            )

    def clean_allowed_categories(self):
        value = self.cleaned_data.get("allowed_categories") or []
        if len(value) == 0:
            raise ValidationError("Выберите хотя бы одну категорию участников.")
        if len(value) > 5:
            raise ValidationError("Можно выбрать не более 5 категорий.")
        return value

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean() or {}
        if cleaned_data.get("sport") == Sport.PADEL:
            cleaned_data["variant"] = TournamentVariant.DOUBLES
            self.errors.pop("variant", None)
        variant = cleaned_data.get("variant")
        gender = cleaned_data.get("gender")
        # "Микст" доступен только для парных турниров
        if variant == "singles" and gender == "mixed":
            raise ValidationError(
                "Категория «Микст» доступна только для парных турниров. "
                "Для одиночных используйте «Любой» (любой пол)."
            )
        duration = cleaned_data.get("duration", self.instance.duration)
        is_one_day = duration == TournamentDuration.SINGLE_DAY
        if is_one_day and not cleaned_data.get("start_time"):
            if "start_time" not in self.errors:
                self.add_error(
                    "start_time", "Укажите время начала однодневного турнира."
                )
        entry_fee = cleaned_data.get("entry_fee")
        allow_postpayment = bool(cleaned_data.get("allow_postpayment"))
        if not is_one_day and (entry_fee is None or entry_fee <= 0):
            self.add_error(
                "entry_fee",
                "Для турнира выходного дня или многодневного турнира укажите сумму вступительного взноса (руб). "
                "По подписке игроки регистрируются бесплатно в рамках лимита; без подписки или при исчерпанном лимите — оплата взноса.",
            )
        if allow_postpayment:
            if entry_fee is None or entry_fee <= 0:
                self.add_error(
                    "allow_postpayment",
                    "Постоплата доступна только при вступительном взносе больше 0 ₽.",
                )
        start_after_fill = bool(cleaned_data.get("start_after_fill"))
        bracket_generated = bool(
            cleaned_data.get("bracket_generated")
            or (self.instance and self.instance.bracket_generated)
        )
        if start_after_fill:
            if not self.instance.pk:
                # До автозапуска даты не используются.
                cleaned_data["registration_deadline"] = None
                cleaned_data["start_date"] = None
                cleaned_data["end_date"] = None
            elif bracket_generated:
                # После старта не затираем даты, даже если поле не пришло в POST.
                for field in ("start_date", "end_date", "registration_deadline"):
                    if cleaned_data.get(field) is None:
                        cleaned_data[field] = getattr(self.instance, field)
            if variant == "doubles":
                if not cleaned_data.get("max_teams"):
                    raise ValidationError(
                        "При «Старте после набора» укажите максимальное "
                        "количество команд — по нему турнир запустится автоматически."
                    )
            else:
                if not cleaned_data.get("max_participants"):
                    raise ValidationError(
                        "При «Старте после набора» укажите максимальное "
                        "количество участников — по нему турнир запустится автоматически."
                    )
        else:
            if not cleaned_data.get("start_date"):
                self.add_error("start_date", "Укажите дату начала турнира.")
        # Автогенерация уникального slug: при одинаковых названиях добавляется суффикс -2, -3 и т.д.
        name = cleaned_data.get("name") or ""
        slug = cleaned_data.get("slug") or ""
        cleaned_data["slug"] = generate_unique_tournament_slug(
            name=name,
            slug=slug or None,
            instance=self.instance,
        )
        city = (cleaned_data.get("city") or "").strip()
        if city and not city_uses_moscow_geo(city):
            cleaned_data["region"] = ""
            cleaned_data["geo_area"] = None
        return cleaned_data


@admin.register(TournamentEntryRefundRequest)
class TournamentEntryRefundRequestAdmin(admin.ModelAdmin):
    """Заявки на возврат взноса (участник удалён с турнира, взнос был оплачен)."""

    change_list_template = "admin/tournaments/base_changelist.html"
    change_form_template = "admin/tournaments/base_change_form.html"
    list_display = ("refund_ref", "tournament", "user", "amount", "removed_at")
    list_filter = ("tournament", "removed_at")
    search_fields = ("refund_ref", "user__email", "user__last_name", "user__first_name")
    readonly_fields = (
        "tournament",
        "user",
        "removed_at",
        "amount",
        "refund_ref",
        "onsite_payment",
    )
    date_hierarchy = "removed_at"


@admin.register(TournamentOnsitePayment)
class TournamentOnsitePaymentAdmin(admin.ModelAdmin):
    """Неизменяемая финансовая карточка с отдельным подтверждением получения денег."""

    change_list_template = "admin/tournaments/base_changelist.html"
    change_form_template = "admin/tournaments/tournamentonsitepayment/change_form.html"
    list_display = (
        "tournament",
        "user",
        "amount",
        "status",
        "received_at",
        "received_by",
    )
    list_filter = ("status", "tournament")
    search_fields = (
        "tournament__name",
        "user__email",
        "user__first_name",
        "user__last_name",
    )
    list_select_related = ("tournament", "user", "received_by")
    readonly_fields = (
        "tournament",
        "user",
        "amount",
        "status",
        "created_at",
        "received_at",
        "received_by",
        "closed_at",
        "closed_reason",
    )
    actions = None

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Создавать ожидание может только проверенная регистрация участника."""
        return False

    def has_delete_permission(
        self, request: HttpRequest, obj: TournamentOnsitePayment | None = None
    ) -> bool:
        """Не удалять ожидания и отметки фактического получения даже суперпользователю."""
        return False

    def _can_confirm_receipt(
        self, request: HttpRequest, payment: TournamentOnsitePayment
    ) -> bool:
        """Требовать права изменения финансовой карточки и самого турнира одновременно."""
        return bool(
            self.has_change_permission(request, payment)
            and cast(User, request.user).has_perm("tournaments.change_tournament")
        )

    def get_urls(self) -> list[Any]:
        """Добавить защищённый admin-маршрут отдельного подтверждения получения."""
        return [
            path(
                "<int:object_id>/confirm-receipt/",
                self.admin_site.admin_view(self.confirm_receipt_view),
                name="tournaments_tournamentonsitepayment_confirm_receipt",
            ),
        ] + cast(list[Any], super().get_urls())

    @method_decorator(require_POST)
    def confirm_receipt_view(
        self, request: HttpRequest, object_id: int
    ) -> HttpResponse:
        """Подтвердить получение через POST/CSRF и однократно записать действие в журнал."""
        payment = get_object_or_404(TournamentOnsitePayment, pk=object_id)
        if not self._can_confirm_receipt(request, payment):
            raise PermissionDenied
        try:
            with transaction.atomic():
                confirmed = confirm_onsite_payment(
                    payment.tournament, payment.pk, received_by=cast(User, request.user)
                )
                if confirmed:
                    self.log_change(
                        request, payment, "Получение взноса на корте подтверждено."
                    )
        except RegistrationPaymentError as exc:
            self.message_user(request, str(exc), level=messages.ERROR)
        else:
            self.message_user(
                request,
                (
                    "Получение взноса подтверждено."
                    if confirmed
                    else "Получение уже подтверждено ранее."
                ),
                level=messages.SUCCESS if confirmed else messages.INFO,
            )
        return HttpResponseRedirect(
            reverse(
                "admin:tournaments_tournamentonsitepayment_change", args=[payment.pk]
            )
        )

    def changeform_view(
        self,
        request: HttpRequest,
        object_id: str | None = None,
        form_url: str = "",
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        """Показать карточку без редактирования; поддельный POST историю не изменяет."""
        payment = self.get_object(request, object_id) if object_id is not None else None
        if request.method == "POST" and payment is not None:
            if not self.has_change_permission(request, payment):
                raise PermissionDenied
            self.message_user(
                request,
                "Финансовая история доступна только для чтения.",
                level=messages.INFO,
            )
            return HttpResponseRedirect(
                reverse(
                    "admin:tournaments_tournamentonsitepayment_change",
                    args=[payment.pk],
                )
            )
        context = dict(extra_context or {})
        if payment is not None:
            context["can_confirm_receipt"] = (
                payment.status == TournamentOnsitePayment.Status.EXPECTED
                and self._can_confirm_receipt(request, payment)
            )
            context["confirm_receipt_url"] = reverse(
                "admin:tournaments_tournamentonsitepayment_confirm_receipt",
                args=[payment.pk],
            )
        return super().changeform_view(request, object_id, form_url, context)


@admin.register(TournamentPostpaymentInvoice)
class TournamentPostpaymentInvoiceAdmin(admin.ModelAdmin):
    """Инвойсы постоплаты турниров."""

    change_list_template = "admin/tournaments/base_changelist.html"
    change_form_template = "admin/tournaments/base_change_form.html"
    list_display = ("tournament", "user", "amount", "status", "due_at", "paid_at")
    list_filter = ("status", "tournament")
    search_fields = (
        "tournament__name",
        "user__email",
        "user__first_name",
        "user__last_name",
    )
    list_select_related = ("tournament", "user")
    readonly_fields = (
        "tournament",
        "user",
        "amount",
        "status",
        "due_at",
        "created_at",
        "paid_at",
        "reminder_1h_sent_at",
        "payment_link_resent_at",
        "yookassa_payment_id",
    )


@admin.register(TournamentRegistrationCoverage)
class TournamentRegistrationCoverageAdmin(admin.ModelAdmin):
    """Источники покрытия регистрации на турниры."""

    change_list_template = "admin/tournaments/base_changelist.html"
    change_form_template = "admin/tournaments/base_change_form.html"
    list_display = ("tournament", "user", "coverage_type", "created_at")
    list_filter = ("coverage_type", "tournament")
    search_fields = ("tournament__name", "user__email")
    readonly_fields = ("tournament", "user", "coverage_type", "created_at")


class TournamentGeoAdminMixin:
    """JSON справочника площадок для скрытия московских полей в админке."""

    change_list_template = "admin/tournaments/base_changelist.html"
    change_form_template = "admin/tournaments/tournament/change_form.html"

    @admin.display(description="Взносы на корте: история")
    def onsite_payment_history_display(self, obj: Tournament) -> str:
        """Сохранить доступ ко всем взносам, в том числе после снятия или удаления игрока."""
        if not obj.pk:
            return "—"
        payments = obj.onsite_payments.select_related("user", "received_by")
        if not payments.exists():
            return "Нет оплат на корте."
        return cast(
            str,
            format_html_join(
                "",
                '<p><a href="{}">{}</a> — {} ₽ · {}{}</p>',
                (
                    (
                        reverse(
                            "admin:tournaments_tournamentonsitepayment_change",
                            args=[payment.pk],
                        ),
                        payment.user.get_full_name() or payment.user.email,
                        payment.amount,
                        payment.get_status_display(),
                        (
                            format_html(
                                " · получено {} · подтвердил: {}",
                                timezone.localtime(payment.received_at).strftime(
                                    "%d.%m.%Y %H:%M"
                                ),
                                (
                                    (
                                        payment.received_by.get_full_name()
                                        or payment.received_by.email
                                    )
                                    if payment.received_by is not None
                                    else "—"
                                ),
                            )
                            if payment.received_at is not None
                            else ""
                        ),
                    )
                    for payment in payments
                ),
            ),
        )

    def _outreach_client_payload(self, obj: Tournament | None) -> dict[str, Any]:
        """Собрать конфигурацию и текущие CRM-данные для виджета участников турнира."""
        meta = self.model._meta  # type: ignore[attr-defined]
        url_prefix = f"admin:{meta.app_label}_{meta.model_name}"
        crm_template = reverse("admin:users_playercrm_change", args=[0])
        if obj is not None and obj.pk:
            return {
                "tournament_id": obj.pk,
                "records": serialize_tournament_outreach_map(obj),
                "statuses": outreach_status_options(),
                "call_url": reverse(f"{url_prefix}_outreach_call", args=[obj.pk]),
                "update_url": reverse(f"{url_prefix}_outreach_update", args=[obj.pk]),
                "crm_url_template": crm_template,
            }
        return {
            "tournament_id": None,
            "records": {},
            "statuses": outreach_status_options(),
            "call_url": "",
            "update_url": "",
            "crm_url_template": crm_template,
        }

    def get_urls(self) -> list[Any]:
        """Добавить защищённые admin-эндпоинты CRM-взаимодействий и жизненного цикла по турниру."""
        meta = self.model._meta  # type: ignore[attr-defined]
        prefix = f"{meta.app_label}_{meta.model_name}"
        admin_site = self.admin_site  # type: ignore[attr-defined]
        custom_urls = [
            path(
                "<path:object_id>/outreach/call/",
                admin_site.admin_view(self.outreach_call_view),
                name=f"{prefix}_outreach_call",
            ),
            path(
                "<path:object_id>/outreach/update/",
                admin_site.admin_view(self.outreach_update_view),
                name=f"{prefix}_outreach_update",
            ),
            path(
                "<path:object_id>/lifecycle/open-postpayment/",
                admin_site.admin_view(self.lifecycle_open_postpayment_view),
                name=f"{prefix}_lifecycle_open_postpayment",
            ),
            path(
                "<path:object_id>/lifecycle/cancel-postpayment/",
                admin_site.admin_view(self.lifecycle_cancel_postpayment_view),
                name=f"{prefix}_lifecycle_cancel_postpayment",
            ),
            path(
                "<path:object_id>/lifecycle/extend-registration/",
                admin_site.admin_view(self.lifecycle_extend_registration_view),
                name=f"{prefix}_lifecycle_extend_registration",
            ),
            path(
                "<path:object_id>/lifecycle/cancel-tournament/",
                admin_site.admin_view(self.lifecycle_cancel_tournament_view),
                name=f"{prefix}_lifecycle_cancel_tournament",
            ),
            path(
                "<path:object_id>/lifecycle/reopen-tournament/",
                admin_site.admin_view(self.lifecycle_reopen_tournament_view),
                name=f"{prefix}_lifecycle_reopen_tournament",
            ),
            path(
                "<path:object_id>/lifecycle/generate-structure/",
                admin_site.admin_view(self.lifecycle_generate_structure_view),
                name=f"{prefix}_lifecycle_generate_structure",
            ),
            path(
                "<path:object_id>/lifecycle/generate-playoffs/",
                admin_site.admin_view(self.lifecycle_generate_playoffs_view),
                name=f"{prefix}_lifecycle_generate_playoffs",
            ),
        ]
        return custom_urls + cast(list[Any], super().get_urls())  # type: ignore[misc]

    def _change_url_for_object(self, tournament: Tournament) -> str:
        """Вернуть URL карточки редактирования текущего ModelAdmin."""
        meta = self.model._meta  # type: ignore[attr-defined]
        return str(
            reverse(
                f"admin:{meta.app_label}_{meta.model_name}_change",
                args=[tournament.pk],
            )
        )

    @staticmethod
    def _parse_lifecycle_dates(
        request: HttpRequest,
    ) -> tuple[datetime, date, time | None]:
        """Разобрать дедлайн, дату и время старта из POST-формы жизненного цикла."""
        raw_deadline = (request.POST.get("registration_deadline") or "").strip()
        raw_start_date = (request.POST.get("start_date") or "").strip()
        raw_start_time = (request.POST.get("start_time") or "").strip()
        if not raw_deadline:
            raise TournamentLifecycleError(
                "Укажите новый дедлайн регистрации.", field="registration_deadline"
            )
        if not raw_start_date:
            raise TournamentLifecycleError(
                "Укажите дату начала турнира.", field="start_date"
            )
        try:
            parsed_deadline = datetime.fromisoformat(raw_deadline)
        except ValueError as exc:
            raise TournamentLifecycleError(
                "Некорректный формат даты и времени дедлайна.",
                field="registration_deadline",
            ) from exc
        if timezone.is_naive(parsed_deadline):
            parsed_deadline = timezone.make_aware(
                parsed_deadline, timezone.get_current_timezone()
            )
        try:
            parsed_start_date = date.fromisoformat(raw_start_date)
        except ValueError as exc:
            raise TournamentLifecycleError(
                "Некорректный формат даты начала.", field="start_date"
            ) from exc
        parsed_start_time: time | None = None
        if raw_start_time:
            try:
                parsed_start_time = time.fromisoformat(raw_start_time)
            except ValueError as exc:
                raise TournamentLifecycleError(
                    "Некорректный формат времени начала.", field="start_time"
                ) from exc
        return parsed_deadline, parsed_start_date, parsed_start_time

    @method_decorator(require_POST)
    def lifecycle_open_postpayment_view(
        self, request: HttpRequest, object_id: str
    ) -> HttpResponse:
        """Запустить окно постоплаты из панели управления карточки турнира."""
        tournament = get_object_or_404(Tournament, pk=object_id)
        if not self.has_change_permission(request, tournament):  # type: ignore[attr-defined]
            raise PermissionDenied
        force = request.POST.get("force") in ("1", "true", "on")
        _report_postpayment_window_opened(request, tournament, force=force)
        return HttpResponseRedirect(self._change_url_for_object(tournament))

    @method_decorator(require_POST)
    def lifecycle_cancel_postpayment_view(
        self, request: HttpRequest, object_id: str
    ) -> HttpResponse:
        """Остановить активное окно постоплаты без отмены турнира."""
        tournament = get_object_or_404(Tournament, pk=object_id)
        if not self.has_change_permission(request, tournament):  # type: ignore[attr-defined]
            raise PermissionDenied
        try:
            cancelled_count = cancel_postpayment_window(
                tournament,
                notify_participants=True,
                reason="решение администратора",
            )
        except PostpaymentWindowError as exc:
            self.message_user(request, str(exc), level=messages.ERROR)  # type: ignore[attr-defined]
        else:
            self.log_change(  # type: ignore[attr-defined]
                request,
                tournament,
                f"Окно постоплаты остановлено (отменено счетов: {cancelled_count}).",
            )
            self.message_user(  # type: ignore[attr-defined]
                request,
                (
                    f"Окно постоплаты остановлено. Отменено ожидающих счетов: {cancelled_count}. "
                    "Участники уведомлены, оплаченные счета сохранены."
                ),
                level=messages.SUCCESS,
            )
        return HttpResponseRedirect(self._change_url_for_object(tournament))

    @method_decorator(require_POST)
    def lifecycle_extend_registration_view(
        self, request: HttpRequest, object_id: str
    ) -> HttpResponse:
        """Продлить дедлайн регистрации и при необходимости сдвинуть дату старта."""
        tournament = get_object_or_404(Tournament, pk=object_id)
        if not self.has_change_permission(request, tournament):  # type: ignore[attr-defined]
            raise PermissionDenied
        try:
            deadline, start_dt, start_tm = self._parse_lifecycle_dates(request)
            extend_registration(
                tournament,
                registration_deadline=deadline,
                start_date=start_dt,
                start_time=start_tm,
            )
        except TournamentLifecycleError as exc:
            self.message_user(request, str(exc), level=messages.ERROR)  # type: ignore[attr-defined]
        else:
            deadline_text = timezone.localtime(deadline).strftime("%d.%m.%Y %H:%M")
            self.log_change(  # type: ignore[attr-defined]
                request,
                tournament,
                f"Регистрация продлена до {deadline_text} (старт {start_dt:%d.%m.%Y}).",
            )
            self.message_user(  # type: ignore[attr-defined]
                request,
                f"Регистрация продлена до {deadline_text}, старт турнира: {start_dt:%d.%m.%Y}.",
                level=messages.SUCCESS,
            )
        return HttpResponseRedirect(self._change_url_for_object(tournament))

    @method_decorator(require_POST)
    def lifecycle_cancel_tournament_view(
        self, request: HttpRequest, object_id: str
    ) -> HttpResponse:
        """Отменить турнир с возвратом FT и закрытием постоплаты."""
        tournament = get_object_or_404(Tournament, pk=object_id)
        if not self.has_change_permission(request, tournament):  # type: ignore[attr-defined]
            raise PermissionDenied
        if tournament.status == TournamentStatus.COMPLETED:
            self.message_user(  # type: ignore[attr-defined]
                request,
                "Завершённый турнир нельзя отменить.",
                level=messages.ERROR,
            )
            return HttpResponseRedirect(self._change_url_for_object(tournament))
        cancel_tournament(tournament)
        self.log_change(request, tournament, "Турнир отменён администратором.")  # type: ignore[attr-defined]
        self.message_user(  # type: ignore[attr-defined]
            request,
            "Турнир отменён. Окно постоплаты закрыто, участникам возвращены FT и отправлены уведомления.",
            level=messages.SUCCESS,
        )
        return HttpResponseRedirect(self._change_url_for_object(tournament))

    @method_decorator(require_POST)
    def lifecycle_reopen_tournament_view(
        self, request: HttpRequest, object_id: str
    ) -> HttpResponse:
        """Возобновить набор на отменённый турнир с новыми датами."""
        tournament = get_object_or_404(Tournament, pk=object_id)
        if not self.has_change_permission(request, tournament):  # type: ignore[attr-defined]
            raise PermissionDenied
        try:
            deadline, start_dt, start_tm = self._parse_lifecycle_dates(request)
            reopen_tournament(
                tournament,
                start_date=start_dt,
                registration_deadline=deadline,
                start_time=start_tm,
            )
        except TournamentLifecycleError as exc:
            self.message_user(request, str(exc), level=messages.ERROR)  # type: ignore[attr-defined]
        else:
            deadline_text = timezone.localtime(deadline).strftime("%d.%m.%Y %H:%M")
            self.log_change(  # type: ignore[attr-defined]
                request,
                tournament,
                f"Турнир возобновлён (дедлайн {deadline_text}, старт {start_dt:%d.%m.%Y}).",
            )
            self.message_user(  # type: ignore[attr-defined]
                request,
                f"Набор на турнир возобновлён до {deadline_text}.",
                level=messages.SUCCESS,
            )
        return HttpResponseRedirect(self._change_url_for_object(tournament))

    @method_decorator(require_POST)
    def lifecycle_generate_structure_view(
        self, request: HttpRequest, object_id: str
    ) -> HttpResponse:
        """Сформировать сетку или группы турнира по его текущему формату."""
        tournament = get_object_or_404(Tournament, pk=object_id)
        if not self.has_change_permission(request, tournament):  # type: ignore[attr-defined]
            raise PermissionDenied
        format_generators: dict[str, Callable[[Tournament], tuple[bool, str]]] = {
            str(TournamentFormat.SINGLE_ELIMINATION): generate_bracket,
            str(TournamentFormat.OLYMPIC_CONSOLATION): generate_olympic_bracket,
            str(TournamentFormat.ROUND_ROBIN): generate_round_robin_bracket,
            str(TournamentFormat.WEEKEND_DAY): tvd_generate_groups,
        }
        generator = format_generators.get(tournament.format)
        if generator is None:
            self.message_user(  # type: ignore[attr-defined]
                request,
                "Для ручного формата пары создаются на публичной странице турнира.",
                level=messages.INFO,
            )
            return HttpResponseRedirect(self._change_url_for_object(tournament))
        _admin_generate_bracket_after_postpayment(request, tournament, generator)
        return HttpResponseRedirect(self._change_url_for_object(tournament))

    @method_decorator(require_POST)
    def lifecycle_generate_playoffs_view(
        self, request: HttpRequest, object_id: str
    ) -> HttpResponse:
        """Сформировать плей-офф группового турнира из карточки админки."""
        tournament = get_object_or_404(Tournament, pk=object_id)
        if not self.has_change_permission(request, tournament):  # type: ignore[attr-defined]
            raise PermissionDenied
        ok, msg = tvd_generate_playoffs(tournament)
        self.message_user(  # type: ignore[attr-defined]
            request,
            msg,
            level=messages.SUCCESS if ok else messages.WARNING,
        )
        return HttpResponseRedirect(self._change_url_for_object(tournament))

    def _build_lifecycle_panel_context(
        self, request: HttpRequest, obj: Tournament | None
    ) -> dict[str, Any] | None:
        """Собрать контекст операционной панели управления жизненным циклом турнира."""
        if obj is None or not obj.pk:
            return None
        meta = self.model._meta  # type: ignore[attr-defined]
        url_prefix = f"admin:{meta.app_label}_{meta.model_name}"
        now = timezone.now()
        current_fill = obj.get_current_fill_count()
        min_required = obj.get_min_fill_required()
        max_limit = obj.get_max_fill_limit()
        is_underfilled = not obj.has_minimum_participants()
        is_closed = obj.status in (
            TournamentStatus.CANCELLED,
            TournamentStatus.COMPLETED,
        )
        window_open = (
            obj.postpayment_window_started_at is not None
            and not is_closed
            and not obj.bracket_generated
        )
        decision_required = is_postpayment_decision_required(obj, now=now)
        pending_users = get_pending_postpayment_users(obj)
        progress = get_postpayment_progress(obj)

        status_pill_map = {
            TournamentStatus.UPCOMING: "tws-pill--blue",
            TournamentStatus.ACTIVE: "tws-pill--green",
            TournamentStatus.GROUP_STAGE: "tws-pill--green",
            TournamentStatus.PLAYOFFS: "tws-pill--green",
            TournamentStatus.COMPLETED: "tws-pill--neutral",
            TournamentStatus.CANCELLED: "tws-pill--red",
        }
        tone = ""
        if obj.status == TournamentStatus.CANCELLED:
            tone = "cancelled"
        elif decision_required:
            tone = "warn"
        elif window_open:
            tone = "active-window"
        elif (
            is_underfilled
            and not obj.bracket_generated
            and obj.status != TournamentStatus.COMPLETED
        ):
            tone = "warn"

        can_open_postpayment = bool(
            obj.allow_postpayment
            and not window_open
            and not obj.bracket_generated
            and not is_closed
            and len(pending_users) > 0
        )
        is_manual_format = obj.format == getattr(
            TournamentFormat, "FREE_FORM", "free_form"
        )
        can_generate_structure = bool(
            not obj.bracket_generated
            and not is_closed
            and not is_manual_format
            and current_fill >= 2
        )
        generate_label = (
            "Сформировать группы"
            if obj.format == TournamentFormat.WEEKEND_DAY
            else "Сформировать сетку"
        )
        if decision_required:
            generate_label = "Запустить турнир с текущим составом"
        elif window_open and bool(progress["completed"]):
            generate_label = f"Завершить постоплату и {generate_label.lower()}"

        can_generate_playoffs = bool(
            obj.format == TournamentFormat.WEEKEND_DAY
            and obj.bracket_generated
            and obj.status in (TournamentStatus.GROUP_STAGE, TournamentStatus.ACTIVE)
        )

        base_deadline = (
            timezone.localtime(obj.registration_deadline)
            if obj.registration_deadline and obj.registration_deadline > now
            else timezone.localtime(now + timedelta(days=2)).replace(
                hour=18, minute=0, second=0, microsecond=0
            )
        )
        base_start_date = (
            obj.start_date
            if obj.start_date and obj.start_date >= base_deadline.date()
            else base_deadline.date() + timedelta(days=1)
        )
        default_time_str = (
            obj.start_time.strftime("%H:%M") if obj.start_time is not None else "12:00"
        )

        public_url = ""
        manage_url = ""
        if obj.slug:
            try:
                public_url = str(reverse("tournament_detail", args=[obj.slug]))
                manage_url = str(reverse("tournament_manage", args=[obj.slug]))
            except Exception:
                public_url = ""
                manage_url = ""

        return {
            "can_change": bool(self.has_change_permission(request, obj)),  # type: ignore[attr-defined]
            "tone": tone,
            "status": obj.status,
            "status_label": obj.get_status_display(),
            "status_pill_class": status_pill_map.get(obj.status, "tws-pill--neutral"),
            "allow_postpayment": obj.allow_postpayment,
            "deadline_hours": obj.get_postpayment_deadline_hours(),
            "bracket_generated": obj.bracket_generated,
            "current_fill": current_fill,
            "min_required": min_required,
            "max_limit": max_limit,
            "fill_unit": "команд" if obj.is_doubles() else "участников",
            "is_underfilled": is_underfilled,
            "registration_deadline": obj.registration_deadline,
            "planned_postpayment_open": obj.get_planned_postpayment_open_at(),
            "window_open": window_open,
            "decision_required": decision_required,
            "window_started_at": obj.postpayment_window_started_at,
            "window_ends_at": obj.get_postpayment_window_ends_at(),
            "progress": progress,
            "auto_cancel_at": (
                obj.insufficient_participants_notified_at + timedelta(hours=3)
                if obj.insufficient_participants_notified_at
                else None
            ),
            "public_url": public_url,
            "manage_url": manage_url,
            "can_open_postpayment": can_open_postpayment,
            "can_generate_structure": can_generate_structure,
            "generate_button_label": generate_label,
            "generate_confirm_text": f"{generate_label} для турнира «{obj.name}»?",
            "can_generate_playoffs": can_generate_playoffs,
            "can_extend_registration": bool(
                not obj.bracket_generated and not is_closed and not obj.start_after_fill
            ),
            "can_cancel_tournament": not is_closed,
            "can_reopen_tournament": bool(
                obj.status == TournamentStatus.CANCELLED and not obj.bracket_generated
            ),
            "default_deadline_input": base_deadline.strftime("%Y-%m-%dT%H:%M"),
            "default_start_date_input": base_start_date.strftime("%Y-%m-%d"),
            "default_start_time_input": default_time_str,
            "show_start_time_input": bool(
                obj.duration == TournamentDuration.SINGLE_DAY
                or obj.start_time is not None
            ),
            "require_start_time": obj.duration == TournamentDuration.SINGLE_DAY,
            "urls": {
                "open_postpayment": reverse(
                    f"{url_prefix}_lifecycle_open_postpayment", args=[obj.pk]
                ),
                "cancel_postpayment": reverse(
                    f"{url_prefix}_lifecycle_cancel_postpayment", args=[obj.pk]
                ),
                "extend_registration": reverse(
                    f"{url_prefix}_lifecycle_extend_registration", args=[obj.pk]
                ),
                "cancel_tournament": reverse(
                    f"{url_prefix}_lifecycle_cancel_tournament", args=[obj.pk]
                ),
                "reopen_tournament": reverse(
                    f"{url_prefix}_lifecycle_reopen_tournament", args=[obj.pk]
                ),
                "generate_structure": reverse(
                    f"{url_prefix}_lifecycle_generate_structure", args=[obj.pk]
                ),
                "generate_playoffs": reverse(
                    f"{url_prefix}_lifecycle_generate_playoffs", args=[obj.pk]
                ),
            },
        }

    @staticmethod
    def _parse_json_body(request: HttpRequest) -> dict[str, Any]:
        """Разобрать JSON-тело POST-запроса CRM-виджета."""
        if not request.body:
            return {}
        try:
            data = json.loads(request.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Некорректный формат JSON-запроса.") from exc
        if not isinstance(data, dict):
            raise ValueError("Ожидался JSON-объект.")
        return data

    @method_decorator(require_POST)
    def outreach_call_view(self, request: HttpRequest, object_id: str) -> JsonResponse:
        """Зафиксировать звонок игроку из карточки турнира."""
        tournament = get_object_or_404(Tournament, pk=object_id)
        if not self.has_change_permission(request, tournament):  # type: ignore[attr-defined]
            raise PermissionDenied
        try:
            data = self._parse_json_body(request)
            player_id = int(data.get("player_id", 0))
        except (TypeError, ValueError) as exc:
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)
        player = get_object_or_404(Player, pk=player_id)
        record = record_player_call(
            tournament,
            player,
            actor=cast(User, request.user),
        )
        return JsonResponse({"ok": True, "record": serialize_outreach(record)})

    @method_decorator(require_POST)
    def outreach_update_view(
        self, request: HttpRequest, object_id: str
    ) -> JsonResponse:
        """Сохранить статус, дату перезвона и/или заметку по игроку в турнире."""
        tournament = get_object_or_404(Tournament, pk=object_id)
        if not self.has_change_permission(request, tournament):  # type: ignore[attr-defined]
            raise PermissionDenied
        try:
            data = self._parse_json_body(request)
            player_id = int(data.get("player_id", 0))
        except (TypeError, ValueError) as exc:
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)
        player = get_object_or_404(Player, pk=player_id)
        try:
            record = update_player_outreach(
                tournament,
                player,
                actor=cast(User, request.user),
                status=data["status"] if "status" in data else None,
                callback_date=data.get("callback_date"),
                callback_date_provided="callback_date" in data,
                note=data["note"] if "note" in data else None,
            )
        except ValueError as exc:
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)
        return JsonResponse({"ok": True, "record": serialize_outreach(record)})

    def save_related(
        self,
        request: HttpRequest,
        form: forms.ModelForm,
        formsets: Any,
        change: bool,
    ) -> None:
        """Сохранить отложенные CRM-данные при создании турнира и логировать состав участников."""
        tournament = cast(Tournament, form.instance)
        previous_ids: set[int] = (
            set(tournament.participants.values_list("pk", flat=True))
            if change and tournament.pk
            else set()
        )
        super().save_related(request, form, formsets, change)  # type: ignore[misc]

        raw_pending = (request.POST.get("outreach_pending_payload") or "").strip()
        if raw_pending:
            try:
                pending_payload = json.loads(raw_pending)
            except json.JSONDecodeError:
                pending_payload = {}
            if isinstance(pending_payload, dict) and pending_payload:
                apply_pending_outreach_payload(
                    tournament,
                    pending_payload,
                    actor=cast(User, request.user),
                )

        current_ids = set(tournament.participants.values_list("pk", flat=True))
        added_ids = current_ids - previous_ids
        removed_ids = previous_ids - current_ids
        if added_ids:
            mark_players_participating(
                tournament,
                added_ids,
                actor=cast(User, request.user),
            )
        if removed_ids:
            clear_participating_status(
                tournament,
                removed_ids,
                actor=cast(User, request.user),
            )
        log_participant_membership_changes(
            tournament,
            added_player_ids=added_ids,
            removed_player_ids=removed_ids,
            actor=cast(User, request.user),
        )
        if added_ids:
            notify_players_added_by_admin(tournament, added_ids)

    def _safe_unsaved_redirect(
        self, request: HttpRequest
    ) -> HttpResponseRedirect | None:
        """Вернуть безопасный редирект после «Сохранить и перейти» в модальном окне."""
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
        obj: Tournament,
        post_url_continue: str | None = None,
    ) -> HttpResponse:
        """После сохранения нового турнира перейти по целевой ссылке, если она передана."""
        response = cast(
            HttpResponse,
            super().response_add(request, obj, post_url_continue),  # type: ignore[misc]
        )
        custom_redirect = self._safe_unsaved_redirect(request)
        return custom_redirect if custom_redirect is not None else response

    def response_change(
        self,
        request: HttpRequest,
        obj: Tournament,
    ) -> HttpResponse:
        """После сохранения изменений турнира перейти по целевой ссылке, если она передана."""
        response = cast(
            HttpResponse,
            super().response_change(request, obj),  # type: ignore[misc]
        )
        custom_redirect = self._safe_unsaved_redirect(request)
        return custom_redirect if custom_redirect is not None else response

    def changeform_view(
        self,
        request: HttpRequest,
        object_id: str | None = None,
        form_url: str = "",
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        """Добавить справочник площадок и CRM-данные в контекст формы турнира.

        Args:
            request: HTTP-запрос админки.
            object_id: PK редактируемого турнира либо None на создании.
            form_url: URL формы.
            extra_context: Дополнительный контекст шаблона.

        Returns:
            HttpResponse: Страница добавления или изменения.
        """
        extra_context = extra_context or {}
        extra_context["geo_areas_payload"] = geo_areas_client_payload()
        obj = self.get_object(request, object_id) if object_id is not None else None  # type: ignore[attr-defined]
        extra_context["outreach_payload"] = self._outreach_client_payload(obj)
        extra_context["lifecycle_panel"] = self._build_lifecycle_panel_context(
            request, obj
        )
        return super().changeform_view(  # type: ignore[misc]
            request, object_id, form_url, extra_context
        )


@admin.register(Tournament)
class TournamentAdmin(TournamentGeoAdminMixin, admin.ModelAdmin):
    form = TournamentAdminForm
    inlines = [TournamentTeamInline, TournamentPhotoInline]

    """Admin for Tournament model.

    Страница добавления турнира: базовая информация + выбор формата.
    Поля формата появляются динамически при выборе (одноэтапная сетка, олимпийская, круговой).
    """

    list_display = (
        "name",
        "city",
        "format",
        "duration",
        "variant",
        "gender",
        "allowed_skill_levels",
        "fill_summary_display",
        "postpayment_badge_display",
        "status",
        "bracket_generated",
        "start_date",
        "registration_deadline",
        "court",
    )
    list_filter = (
        "status",
        "format",
        "duration",
        "variant",
        "sport",
        "allow_postpayment",
        "bracket_generated",
        "city",
        "region",
        "geo_area",
        "gender",
        "tournament_type",
    )
    search_fields = ("name", "slug", "description", "city")
    list_editable = ("status",)
    prepopulated_fields = {"slug": ("name",)}
    autocomplete_fields = ("court",)
    date_hierarchy = "start_date"
    readonly_fields = (
        "insufficient_participants_notified_at",
        "min_fill_reached_notified_at",
        "completion_notified_at",
        "postpayment_window_started_at",
        "postpayment_preopen_notified_at",
        "postpayment_decision_required_at",
        "postpayment_window_schedule_display",
        "participant_payment_status_display",
        "onsite_payment_history_display",
    )
    actions = [
        settle_postpayment_fancoin_action,
        cancel_postpayment_window_action,
        generate_fan_bracket_action,
        generate_olympic_bracket_action,
        generate_round_robin_bracket_action,
        generate_tvd_groups_action,
        generate_tvd_playoffs_action,
        finalize_tvd_action,
        backfill_tvd_standings_action,
        cancel_tournament_admin_action,
    ]

    @admin.display(description="Набор")
    def fill_summary_display(self, obj: Tournament) -> str:
        """Компактный индикатор набора участников или команд относительно минимума и максимума."""
        current = obj.get_current_fill_count()
        min_req = obj.get_min_fill_required()
        max_lim = obj.get_max_fill_limit()
        unit = "пар" if obj.is_doubles() else "уч."
        parts = [str(current)]
        if max_lim:
            parts = [f"{current}/{max_lim}"]
        label = f"{parts[0]} {unit}"
        if (
            min_req
            and current < min_req
            and not obj.bracket_generated
            and obj.status
            not in (
                TournamentStatus.CANCELLED,
                TournamentStatus.COMPLETED,
            )
        ):
            return str(
                format_html(
                    '<span class="tws-pill tws-pill--amber" title="Минимум для старта: {}">{} (мин. {})</span>',
                    min_req,
                    label,
                    min_req,
                )
            )
        return str(
            format_html('<span class="tws-pill tws-pill--neutral">{}</span>', label)
        )

    @admin.display(description="Постоплата")
    def postpayment_badge_display(self, obj: Tournament) -> str:
        """Наглядный статус окна постоплаты в списке турниров."""
        if not obj.allow_postpayment:
            return str(mark_safe('<span style="color:#8c959f;">—</span>'))
        if obj.postpayment_window_started_at is not None:
            if obj.bracket_generated or obj.status in (
                TournamentStatus.CANCELLED,
                TournamentStatus.COMPLETED,
            ):
                return str(
                    mark_safe('<span class="tws-pill tws-pill--green">Закрыто</span>')
                )
            progress = get_postpayment_progress(obj)
            if is_postpayment_decision_required(obj):
                return str(
                    format_html(
                        '<span class="tws-pill tws-pill--red" title="Срок постоплаты истёк, не оплатили: {}">Требует решения ({}/{})</span>',
                        progress["pending"],
                        progress["paid"],
                        progress["total"],
                    )
                )
            return str(
                format_html(
                    '<span class="tws-pill tws-pill--blue" title="Ожидают оплату: {}">Открыто ({}/{})</span>',
                    progress["pending"],
                    progress["paid"],
                    progress["total"],
                )
            )
        return str(
            format_html(
                '<span class="tws-pill tws-pill--neutral">Вкл. ({} ч)</span>',
                obj.get_postpayment_deadline_hours(),
            )
        )

    def get_inlines(
        self, request: HttpRequest, obj: Tournament | None = None
    ) -> list[type[admin.options.InlineModelAdmin]]:
        """Показать группы в общей карточке группового турнира."""
        inlines = list(super().get_inlines(request, obj))
        if obj is not None and obj.format == TournamentFormat.WEEKEND_DAY:
            inlines.append(TVDGroupInline)
        return inlines

    def allowed_skill_levels(self, obj) -> str:
        """Отображение допущенных уровней участников с их числовыми диапазонами."""
        # Здесь важно показать и название уровня, и его числовой диапазон (NTRP),
        # чтобы администратору было сразу понятно, кого пускает турнир.
        codes = list(
            obj.allowed_categories.values_list("category", flat=True).order_by(
                "category"
            )
        )
        if not codes:
            return "—"
        parts = [skill_with_ntrp(code) for code in codes]
        return ", ".join(parts)

    allowed_skill_levels.short_description = "Уровень участников"

    def get_urls(self):
        """Добавить URL отметки звонка по постоплате.

        Returns:
            list: URL-паттерны админки турнира.
        """
        custom_urls = [
            path(
                "<path:object_id>/postpayment-call/<int:user_id>/",
                self.admin_site.admin_view(self.mark_postpayment_call_view),
                name="tournaments_tournament_postpayment_call",
            ),
            path(
                "<path:object_id>/postpayment-confirm/<int:user_id>/",
                self.admin_site.admin_view(self.confirm_postpayment_participation_view),
                name="tournaments_tournament_postpayment_confirm",
            ),
            path(
                "<path:object_id>/postpayment-resend-link/<int:user_id>/",
                self.admin_site.admin_view(self.resend_postpayment_link_view),
                name="tournaments_tournament_postpayment_resend_link",
            ),
            path(
                "<path:object_id>/postpayment-settle-fancoin/",
                self.admin_site.admin_view(self.settle_postpayment_fancoin_view),
                name="tournaments_tournament_postpayment_settle_fancoin",
            ),
        ]
        return custom_urls + super().get_urls()

    def mark_postpayment_call_view(
        self,
        request: HttpRequest,
        object_id: str,
        user_id: int,
    ) -> HttpResponse:
        """Отметить звонок участнику и открыть ``tel:``-ссылку.

        Args:
            request (HttpRequest): Запрос администратора.
            object_id (str): ID турнира.
            user_id (int): ID пользователя участника.

        Returns:
            HttpResponse: Редирект на ``tel:`` или обратно в карточку турнира.
        """
        tournament = get_object_or_404(Tournament, pk=object_id)
        user = get_object_or_404(get_user_model(), pk=user_id)
        mark_postpayment_call(tournament, user, called_by=request.user)
        change_url = reverse(
            "admin:tournaments_tournament_change",
            args=[tournament.pk],
        )
        tel_href = phone_to_tel_href(getattr(user, "phone", "") or "")
        if not tel_href:
            self.message_user(
                request,
                (
                    "Звонок отмечен, но у участника "
                    f"«{user.get_full_name() or user.email}» нет валидного телефона."
                ),
                level=messages.WARNING,
            )
            return HttpResponseRedirect(change_url)
        # Открываем dialer и возвращаем в карточку турнира с обновлённой отметкой.
        nonce = str(getattr(request, "csp_nonce", ""))
        return HttpResponse(
            "<!DOCTYPE html><html><head><meta charset='utf-8'>"
            f"<meta http-equiv='refresh' content='0;url={change_url}'>"
            f"<script nonce='{nonce}'>window.location.href={tel_href!r};</script>"
            "</head><body>"
            f"<p>Открываем звонок… <a href={change_url!r}>Вернуться</a></p>"
            "</body></html>",
            content_type="text/html; charset=utf-8",
        )

    def confirm_postpayment_participation_view(
        self,
        request: HttpRequest,
        object_id: str,
        user_id: int,
    ) -> HttpResponse:
        """Подтвердить участие вручную: покрытие админом и отмена инвойса.

        Args:
            request (HttpRequest): Запрос администратора.
            object_id (str): ID турнира.
            user_id (int): ID пользователя участника.

        Returns:
            HttpResponse: Редирект обратно в карточку турнира.
        """
        tournament = get_object_or_404(Tournament, pk=object_id)
        user = get_object_or_404(get_user_model(), pk=user_id)
        display_name = user.get_full_name() or user.email or f"ID {user.pk}"
        admin_confirm_postpayment_participation(tournament, cast(User, user))
        self.message_user(
            request,
            (
                f"Участие «{display_name}» подтверждено администратором. "
                "Инвойс постоплаты отменён (если был)."
            ),
            level=messages.SUCCESS,
        )
        tournament.refresh_from_db()
        progress = get_postpayment_progress(tournament)
        if tournament.postpayment_window_started_at is not None and bool(
            progress["completed"]
        ):
            ok, msg = finalize_postpayment_window(tournament)
            if ok:
                self.message_user(
                    request,
                    f"Все оплаты закрыты — сетка сформирована. {msg}",
                    level=messages.SUCCESS,
                )
            else:
                self.message_user(
                    request,
                    f"Все оплаты закрыты, но сетку не удалось сформировать: {msg}",
                    level=messages.WARNING,
                )
        return HttpResponseRedirect(
            reverse("admin:tournaments_tournament_change", args=[tournament.pk])
        )

    def resend_postpayment_link_view(
        self,
        request: HttpRequest,
        object_id: str,
        user_id: int,
    ) -> HttpResponse:
        """Повторно отправить участнику ссылку на оплату постоплаты.

        Args:
            request (HttpRequest): Запрос администратора.
            object_id (str): ID турнира.
            user_id (int): ID пользователя участника.

        Returns:
            HttpResponse: Редирект обратно в карточку турнира.
        """
        tournament = get_object_or_404(Tournament, pk=object_id)
        user = get_object_or_404(get_user_model(), pk=user_id)
        display_name = user.get_full_name() or user.email or f"ID {user.pk}"
        ok, msg = resend_postpayment_payment_link(tournament, cast(User, user))
        self.message_user(
            request,
            f"«{display_name}»: {msg}",
            level=messages.SUCCESS if ok else messages.WARNING,
        )
        return HttpResponseRedirect(
            reverse("admin:tournaments_tournament_change", args=[tournament.pk])
        )

    def settle_postpayment_fancoin_view(
        self,
        request: HttpRequest,
        object_id: str,
    ) -> HttpResponse:
        """Списать FT у участников с постоплатой для текущего турнира.

        Args:
            request (HttpRequest): Запрос администратора.
            object_id (str): ID турнира.

        Returns:
            HttpResponse: Редирект обратно в карточку турнира.
        """
        tournament = get_object_or_404(Tournament, pk=object_id)
        change_url = reverse(
            "admin:tournaments_tournament_change",
            args=[tournament.pk],
        )
        if not tournament_needs_fancoin_settlement(tournament):
            self.message_user(
                request,
                "Все участники уже покрыты (FT, ₽ или клубный слот).",
                level=messages.INFO,
            )
            return HttpResponseRedirect(change_url)

        settled = try_settle_pending_users_with_fancoin(tournament)
        progress = get_postpayment_progress(tournament)
        if settled:
            self.message_user(
                request,
                (
                    f"Списано FT у {settled} участников. "
                    f"Ожидают оплату в ₽: {progress['pending']}."
                ),
                level=messages.SUCCESS,
            )
        else:
            pending_users = get_pending_postpayment_users(tournament)
            self.message_user(
                request,
                (
                    f"Списание FT не выполнено для {len(pending_users)} участников — "
                    "проверьте активную подписку и баланс (нужно минимум 3 FT)."
                ),
                level=messages.WARNING,
            )

        tournament.refresh_from_db()
        progress = get_postpayment_progress(tournament)
        if (
            settled
            and tournament.postpayment_window_started_at is not None
            and bool(progress["completed"])
        ):
            ok, msg = finalize_postpayment_window(tournament)
            if ok:
                self.message_user(
                    request,
                    f"Все оплаты закрыты — сетка сформирована. {msg}",
                    level=messages.SUCCESS,
                )
            else:
                self.message_user(
                    request,
                    f"Все оплаты закрыты, но сетку не удалось сформировать: {msg}",
                    level=messages.WARNING,
                )
        return HttpResponseRedirect(change_url)

    def participant_payment_status_display(self, obj: Tournament) -> str:
        """Карточки статусов оплаты участников (удобно на мобильных).

        Args:
            obj (Tournament): Редактируемый турнир.

        Returns:
            str: HTML для readonly-поля.
        """
        if not obj.pk:
            return "—"
        rows = build_participant_payment_statuses(obj)
        if not rows:
            return "Нет зарегистрированных участников."
        progress = get_postpayment_progress(obj)
        summary_parts = [
            f"Всего участников: {len(rows)}",
        ]
        if obj.postpayment_window_started_at:
            summary_parts.append(
                f"инвойсов: {progress['total']}, "
                f"оплачено ₽: {progress['paid']}, "
                f"ожидают ₽: {progress['pending']}"
            )
            started = timezone.localtime(obj.postpayment_window_started_at).strftime(
                "%d.%m.%Y %H:%M"
            )
            hours = obj.get_postpayment_deadline_hours()
            ends_at = obj.get_postpayment_window_ends_at()
            ends_text = (
                timezone.localtime(ends_at).strftime("%d.%m.%Y %H:%M")
                if ends_at
                else "—"
            )
            summary_parts.append(f"окно: {started} → {ends_text} ({hours} ч)")

        settle_url = reverse(
            "admin:tournaments_tournament_postpayment_settle_fancoin",
            args=[obj.pk],
        )
        btn_base = (
            "display:inline-flex; align-items:center; justify-content:center; "
            "box-sizing:border-box; margin:0 0 10px; padding:8px 12px; "
            "border-radius:6px; text-decoration:none; font-size:13px; "
            "font-weight:600; text-align:center; max-width:100%;"
        )
        needs_settle = tournament_needs_fancoin_settlement(obj)
        if needs_settle:
            settle_btn = format_html(
                '<a href="{}" onclick="return confirm('
                "'Списать FT у участников с достаточным балансом? "
                "Инвойсы таких участников будут отменены.'"
                ');" style="{} border:1px solid #8250df; '
                'background:#fbefff; color:#8250df;">'
                "Списать FT у участников с постоплатой</a>",
                settle_url,
                btn_base,
            )
        else:
            settle_btn = format_html(
                '<span style="{} border:1px solid #ccc; '
                'background:#f6f8fa; color:#8c959f;" '
                'title="Нет участников для списания FT">'
                "Списать FT — не требуется</span>",
                btn_base,
            )

        def _card(row: ParticipantPaymentStatus) -> str:
            tone_style = _PAYMENT_STATUS_TONE_STYLES.get(
                row.status_tone, _PAYMENT_STATUS_TONE_STYLES["neutral"]
            )
            call_url = reverse(
                "admin:tournaments_tournament_postpayment_call",
                args=[obj.pk, row.user_id],
            )
            profile_url = reverse(
                "admin:users_player_change",
                args=[row.player_id],
            )
            profile_btn = format_html(
                '<a href="{}" style="'
                "display:inline-flex; padding:3px 7px; "
                "border:1px solid #0b5cad; border-radius:4px; "
                "background:#e8f1fb; color:#0b5cad; text-decoration:none; "
                'font-size:11px; font-weight:600; white-space:nowrap;">'
                "В профиль →</a>",
                profile_url,
            )
            if phone_to_tel_href(row.phone):
                call_btn = format_html(
                    '<a href="{}" style="'
                    "display:inline-flex; padding:6px 10px; "
                    "border:1px solid #0b5cad; border-radius:4px; "
                    "background:#e8f1fb; color:#0b5cad; text-decoration:none; "
                    'font-size:12px; font-weight:600;">Позвонить</a>',
                    call_url,
                )
            else:
                call_btn = mark_safe(
                    '<span style="'
                    "display:inline-flex; padding:6px 10px; "
                    "border:1px solid #ccc; border-radius:4px; "
                    "background:#f6f8fa; color:#8c959f; font-size:12px;"
                    '" title="Телефон не указан">Нет телефона</span>'
                )
            if row.called_at:
                called_label = format_html(
                    '<span style="color:#2da44e; font-size:12px;">звонил: {}</span>',
                    timezone.localtime(row.called_at).strftime("%d.%m.%Y %H:%M"),
                )
            else:
                called_label = mark_safe(
                    '<span style="color:#8c959f; font-size:12px;">не звонил</span>'
                )
            status_html = format_html(
                '<span style="{}">{}</span>',
                tone_style,
                row.status,
            )
            if row.status in ADMIN_CONFIRMABLE_PAYMENT_STATUSES:
                confirm_url = reverse(
                    "admin:tournaments_tournament_postpayment_confirm",
                    args=[obj.pk, row.user_id],
                )
                confirm_btn = format_html(
                    '<a href="{}" onclick="return confirm('
                    "'Подтвердить участие без оплаты? "
                    "Статус станет зелёным, инвойс будет отменён.'"
                    ');" style="'
                    "display:inline-flex; align-items:center; justify-content:center; "
                    "box-sizing:border-box; padding:6px 10px; "
                    "border:1px solid #1a7f37; border-radius:4px; "
                    "background:#dafbe1; color:#1a7f37; text-decoration:none; "
                    "font-size:12px; font-weight:600; "
                    'white-space:nowrap;">'
                    "Подтвердить участие</a>",
                    confirm_url,
                )
            else:
                confirm_btn = mark_safe("")
            if row.status in ADMIN_RESENDABLE_PAYMENT_STATUSES:
                resend_url = reverse(
                    "admin:tournaments_tournament_postpayment_resend_link",
                    args=[obj.pk, row.user_id],
                )
                resend_btn = format_html(
                    '<a href="{}" onclick="return confirm('
                    "'Отправить участнику ссылку на оплату ещё раз?'"
                    ');" style="'
                    "display:inline-flex; align-items:center; justify-content:center; "
                    "box-sizing:border-box; padding:6px 10px; "
                    "border:1px solid #9a6700; border-radius:4px; "
                    "background:#fff8c5; color:#9a6700; text-decoration:none; "
                    "font-size:12px; font-weight:600; "
                    'white-space:nowrap;">'
                    "Отправить ссылку ещё раз</a>",
                    resend_url,
                )
            else:
                resend_btn = mark_safe("")
            if row.link_resent_at:
                resend_label = format_html(
                    '<span style="color:#9a6700; font-size:12px;">'
                    "отправлено: {}</span>",
                    timezone.localtime(row.link_resent_at).strftime("%d.%m.%Y %H:%M"),
                )
            else:
                resend_label = mark_safe("")
            action_btns = format_html("{}{}{}", confirm_btn, resend_btn, resend_label)
            # На широком экране — 3 колонки в ряд; на узком flex переносит вниз.
            return cast(
                str,
                format_html(
                    '<div style="'
                    "box-sizing:border-box; width:100%; max-width:100%; "
                    "margin:0 0 8px; padding:10px 12px; "
                    "border:1px solid #d0d7de; border-radius:8px; "
                    "background:var(--body-bg, #fff); "
                    "display:flex; flex-wrap:wrap; gap:10px 20px; "
                    "align-items:flex-start; "
                    'overflow-wrap:anywhere; word-break:break-word;">'
                    '<div style="flex:1 1 170px; min-width:150px;">'
                    '<div style="display:flex; flex-wrap:wrap; gap:7px; '
                    "align-items:center; font-weight:600; font-size:14px; "
                    'margin-bottom:6px;">{}{}</div>'
                    '<div style="display:flex; flex-wrap:wrap; gap:8px; '
                    'align-items:center;">{}{}</div>'
                    "</div>"
                    '<div style="flex:1 1 220px; min-width:160px;">'
                    '<div style="font-size:11px; color:#656d76; '
                    'margin-bottom:4px;">Статус</div>'
                    '<div style="display:flex; flex-direction:column; '
                    'gap:8px; align-items:flex-start;">'
                    "{}"
                    '<div style="display:flex; flex-wrap:wrap; gap:8px; '
                    'align-items:center; width:100%;">{}</div>'
                    "</div>"
                    "</div>"
                    '<div style="flex:2 1 240px; min-width:180px;">'
                    '<div style="font-size:11px; color:#656d76; '
                    'margin-bottom:4px;">Детали</div>'
                    '<div style="font-size:12px; color:#656d76; '
                    'line-height:1.45;">{}</div>'
                    "</div>"
                    "</div>",
                    row.display_name,
                    profile_btn,
                    call_btn,
                    called_label,
                    status_html,
                    action_btns,
                    row.details,
                ),
            )

        cards = format_html_join(
            "",
            "{}",
            ((_card(row),) for row in rows),
        )
        legend = format_html(
            "<p style='margin:8px 0 0; font-size:12px; line-height:1.5'>"
            '<span style="{}">■</span> оплачено &nbsp; '
            '<span style="{}">■</span> ожидает оплату &nbsp; '
            '<span style="{}">■</span> ждёт окно постоплаты'
            "</p>",
            _PAYMENT_STATUS_TONE_STYLES["success"],
            _PAYMENT_STATUS_TONE_STYLES["danger"],
            _PAYMENT_STATUS_TONE_STYLES["warning"],
        )
        summary = format_html(
            '<div style="margin-bottom:8px; font-size:13px; '
            'line-height:1.5; overflow-wrap:anywhere;">{}</div>{}',
            format_html_join(
                " · ",
                "{}",
                ((part,) for part in summary_parts),
            ),
            settle_btn,
        )
        return cast(
            str,
            format_html(
                '<div style="box-sizing:border-box; width:100%; max-width:100%; '
                'overflow-x:hidden;">'
                "{}<div style='margin-top:4px'>{}</div>{}"
                "</div>",
                summary,
                cards,
                legend,
            ),
        )

    participant_payment_status_display.short_description = (
        "Оплата и постоплата участников"
    )

    def get_queryset(self, request):
        """
        Исключить турниры клубов из списка платформенных.

        Args:
            request: HTTP-запрос админки.

        Returns:
            QuerySet с ``club`` равным NULL.
        """
        qs = super().get_queryset(request)
        return order_with_cancelled_last(
            qs.filter(club__isnull=True)
            .select_related("court")
            .prefetch_related("allowed_categories", "participants", "teams"),
            "-start_date",
        )

    def changelist_view(self, request, extra_context=None):
        """Показать в админке статус активных окон постоплаты."""
        pending_qs = get_pending_postpayment_invoices().filter(
            tournament__club__isnull=True,
            tournament__bracket_generated=False,
        )
        pending_total = pending_qs.count()
        if pending_total:
            tournaments = list(
                Tournament.objects.filter(
                    pk__in=pending_qs.values_list("tournament_id", flat=True).distinct()
                )
                .only("id", "name")
                .order_by("name")
            )
            links = format_html_join(
                ", ",
                '<a href="{}">{}</a>',
                (
                    (
                        reverse(
                            "admin:tournaments_tournament_change",
                            args=[tournament.pk],
                        ),
                        tournament.name,
                    )
                    for tournament in tournaments
                ),
            )
            self.message_user(
                request,
                format_html(
                    "Активна постоплата: ожидается оплата от {} участников "
                    "в {} турнирах: {}.",
                    pending_total,
                    len(tournaments),
                    links,
                ),
                level=messages.WARNING,
            )
        return super().changelist_view(request, extra_context=extra_context)

    def postpayment_window_schedule_display(self, obj: Tournament) -> str:
        """Показать расписание окна постоплаты (старт, длительность, конец).

        Args:
            obj (Tournament): Турнир.

        Returns:
            str: Текст для readonly-поля.
        """
        if not obj.pk:
            return "—"
        hours = obj.get_postpayment_deadline_hours()
        if not obj.allow_postpayment:
            return "Постоплата выключена."
        if obj.postpayment_window_started_at is None:
            planned = obj.get_planned_postpayment_open_at()
            planned_part = (
                f" Плановый запуск: {timezone.localtime(planned).strftime('%d.%m.%Y %H:%M')}."
                if planned is not None
                else ""
            )
            return (
                f"Окно ещё не открыто.{planned_part} После открытия участникам "
                f"будет дано {hours} ч на оплату (при условии набора минимума участников)."
            )
        started = timezone.localtime(obj.postpayment_window_started_at)
        ends_at = obj.get_postpayment_window_ends_at()
        ends_text = (
            timezone.localtime(ends_at).strftime("%d.%m.%Y %H:%M") if ends_at else "—"
        )
        return (
            f"Старт: {started.strftime('%d.%m.%Y %H:%M')}; "
            f"длительность: {hours} ч; "
            f"оплатить до: {ends_text}."
        )

    postpayment_window_schedule_display.short_description = "Расписание окна постоплаты"

    fieldsets = (
        (
            "Базовая информация",
            {"fields": ("name", "slug", "description", "regulation_extra", "image")},
        ),
        (
            "Структура и продолжительность",
            {
                "fields": ("sport", "format", "variant", "duration"),
                "description": (
                    "Формат определяет сетку, продолжительность — календарь и условия оплаты. "
                    "Любой формат может быть однодневным, выходного дня или многодневным."
                ),
            },
        ),
        (
            "Постоплата: статус оплаты участников",
            {
                "fields": ("participant_payment_status_display",),
                "description": (
                    "Кто оплатил FT или рублями, кому отправлены уведомления, "
                    "кто ещё должен оплатить. «Списать FT…» — проверить баланс "
                    "и закрыть инвойсы. «Позвонить» / «Подтвердить участие» / "
                    "«Отправить ссылку ещё раз» — по участнику. "
                    "Обновите страницу после действий."
                ),
            },
        ),
        (
            "Оплата на корте: история",
            {
                "fields": ("onsite_payment_history_display",),
                "description": (
                    "Выбор оплаты не означает получения денег. Откройте карточку взноса "
                    "для подтверждения фактического получения. Сумма и история не редактируются."
                ),
            },
        ),
        (
            "Постоплата: настройки окна",
            {
                "fields": (
                    "allow_postpayment",
                    "allow_onsite_payment",
                    "postpayment_deadline_hours",
                    "postpayment_window_started_at",
                    "postpayment_preopen_notified_at",
                    "postpayment_decision_required_at",
                    "postpayment_window_schedule_display",
                ),
                "description": (
                    "Сначала включите постоплату и задайте длительность окна в часах. "
                    "Старт заполняется автоматически при открытии окна; за 2 часа до планового "
                    "запуска админ получает напоминание в Telegram."
                ),
            },
        ),
        (
            "Участники, место и календарь",
            {
                "fields": (
                    "entry_fee",
                    "court_has_extra_fee",
                    "city",
                    "region",
                    "geo_area",
                    "court",
                    "gender",
                    "allowed_categories",
                    "tournament_type",
                    "status",
                    "start_after_fill",
                    "start_date",
                    "start_time",
                    "end_date",
                    "registration_deadline",
                    "min_participants",
                    "max_participants",
                    "min_teams",
                    "max_teams",
                    "min_fill_reached_notified_at",
                    "insufficient_participants_notified_at",
                    "completion_notified_at",
                    "bracket_generated",
                    "match_days_per_round",
                    "participants",
                ),
                "description": (
                    "Общие настройки для всех форматов. "
                    "«Старт после набора» — без дат: уведомление при минимуме, "
                    "автозапуск при максимуме."
                ),
                "classes": ("format-common-section",),
            },
        ),
        (
            "Очки за раунды и места",
            {
                "fields": (
                    "fan_points_r1",
                    "fan_points_r2",
                    "fan_points_sf",
                    "fan_points_final",
                    "fan_points_winner",
                ),
                "description": (
                    "<b>Одноэтапная сетка:</b> очки начисляются при вылете из раунда. "
                    "<b>Олимпийская система:</b> очки по итоговому месту (1–2–3–4–5–8–9+). "
                    "<b>Круговой:</b> очки в общий рейтинг начисляются по итоговому месту после завершения турнира "
                    "(1 место = победитель, 2 = финалист, 3–4 = полуфинал, 5–8 = 2 круг, 9+ = 1 круг). "
                    "Внутри кругового турнира места определяются по победам (1 очко за победу, 0 за поражение), эти значения не редактируются.\n\n"
                    "<b>Группы + плей-офф:</b> очки начисляются по итоговым местам после плей-офф. "
                    "<b>Значения по умолчанию:</b> 10–25–45–70–100."
                ),
                "classes": (
                    "format-fan-section",
                    "format-olympic-section",
                    "format-round-robin-section",
                ),
            },
        ),
        (
            "Круговой / группы: формат матча",
            {
                "fields": ("match_format",),
                "classes": ("format-round-robin-section",),
                "description": (
                    "Формат матча влияет на тай-брейки и подсчёт очков в таблице. "
                    "Очки 1 за победу и 0 за поражение используются только для определения мест внутри турнира и не настраиваются."
                ),
            },
        ),
    )

    def save_model(self, request, obj, form, change):
        if change:
            _preserve_completion_notified_at(obj)
        super().save_model(request, obj, form, change)
        selected = form.cleaned_data.get("allowed_categories") or []
        obj.allowed_categories.all().delete()
        for category in selected:
            TournamentAllowedCategory.objects.create(tournament=obj, category=category)
        _schedule_completion_notify_if_status_completed(obj, form, change)

    def formfield_for_choice_field(self, db_field, request, **kwargs):
        """Добавить пустой выбор для формата на странице добавления."""
        if db_field.name == "format":
            resolver_match = getattr(request, "resolver_match", None)
            is_add_page = "/add/" in (request.path or "") or (
                resolver_match
                and "add" in (getattr(resolver_match, "url_name", "") or "")
            )
            if is_add_page:
                kwargs["choices"] = [("", "---------")] + list(db_field.choices)
                kwargs["initial"] = ""
        return super().formfield_for_choice_field(db_field, request, **kwargs)

    class Media:
        css = {"all": ("css/admin_tournament.css",)}
        js = ("js/admin_tournament.js", "js/city_autocomplete.js")


class TVDGroupMemberInline(admin.TabularInline):
    model = TVDGroupMember
    extra = 0
    raw_id_fields = ("player",)
    ordering = ("final_place", "seed")


class TVDGroupInline(admin.TabularInline):
    model = TVDGroup
    extra = 0
    ordering = ("order",)
    show_change_link = True


class TVDTournamentAdminForm(TournamentAdminForm):
    """Форма группового формата с независимым выбором продолжительности."""

    is_free = forms.BooleanField(
        required=False,
        initial=False,
        label="Бесплатный",
        help_text="Если отмечено — взнос 0 ₽, регистрироваться могут все желающие (с учётом категорий). Иначе обязательно укажите сумму взноса.",
    )

    class Meta(TournamentAdminForm.Meta):
        exclude: tuple[str, ...] = ("format", "is_one_day")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.instance.format = TournamentFormat.WEEKEND_DAY
        if self.instance and self.instance.pk and (self.instance.entry_fee or 0) == 0:
            self.fields["is_free"].initial = True

    def clean(self) -> dict[str, Any]:
        if self.cleaned_data.get("is_free"):
            self.cleaned_data["entry_fee"] = 0
        cleaned_data = super().clean()
        is_free = cleaned_data.get("is_free")
        entry_fee = cleaned_data.get("entry_fee")
        if is_free:
            cleaned_data["entry_fee"] = 0
        elif entry_fee is None or (entry_fee is not None and float(entry_fee) <= 0):
            raise ValidationError(
                "Укажите сумму взноса (руб) или отметьте «Бесплатный»."
            )
        return cleaned_data


@admin.register(TVDTournament)
class TVDTournamentAdmin(TournamentGeoAdminMixin, admin.ModelAdmin):
    """Отфильтрованный раздел группового формата любой продолжительности."""

    form = TVDTournamentAdminForm
    inlines = [TVDGroupInline, TournamentTeamInline, TournamentPhotoInline]
    participant_payment_status_display = (
        TournamentAdmin.participant_payment_status_display
    )
    postpayment_window_schedule_display = (
        TournamentAdmin.postpayment_window_schedule_display
    )

    list_display = (
        "name",
        "city",
        "region",
        "geo_area",
        "duration",
        "variant",
        "status",
        "bracket_generated",
        "start_date",
        "max_participants",
    )
    list_filter = (
        "region",
        "geo_area",
        "city",
        "duration",
        "status",
        "bracket_generated",
    )
    search_fields = ("name", "description")
    list_editable = ("status",)
    prepopulated_fields = {"slug": ("name",)}
    autocomplete_fields = ("court",)
    date_hierarchy = "start_date"
    readonly_fields = (
        "insufficient_participants_notified_at",
        "min_fill_reached_notified_at",
        "completion_notified_at",
        "postpayment_window_started_at",
        "postpayment_preopen_notified_at",
        "postpayment_decision_required_at",
        "postpayment_window_schedule_display",
        "participant_payment_status_display",
        "onsite_payment_history_display",
    )
    actions = [
        settle_postpayment_fancoin_action,
        cancel_postpayment_window_action,
        generate_tvd_groups_action,
        generate_tvd_playoffs_action,
        finalize_tvd_action,
        backfill_tvd_standings_action,
        cancel_tournament_admin_action,
    ]

    fieldsets = (
        (
            "Базовая информация",
            {
                "fields": ("name", "slug", "description", "regulation_extra", "image"),
                "description": (
                    "В этом разделе формат фиксирован: группы + плей-офф. "
                    "Пары здесь строятся автоматически. Для свободного сценария "
                    "откройте раздел «Турниры» и выберите "
                    "«Ручной формат»."
                ),
            },
        ),
        (
            "Группы + плей-офф (формат и участники)",
            {
                "fields": (
                    "sport",
                    "variant",
                    "duration",
                    "is_free",
                    "entry_fee",
                    "court_has_extra_fee",
                    "city",
                    "region",
                    "geo_area",
                    "court",
                    "gender",
                    "allowed_categories",
                    "tournament_type",
                    "status",
                    "start_after_fill",
                    "start_date",
                    "start_time",
                    "end_date",
                    "registration_deadline",
                    "min_participants",
                    "max_participants",
                    "min_teams",
                    "max_teams",
                    "min_fill_reached_notified_at",
                    "insufficient_participants_notified_at",
                    "completion_notified_at",
                    "bracket_generated",
                    "match_days_per_round",
                    "participants",
                ),
            },
        ),
        (
            "Оплата и постоплата",
            {
                "fields": (
                    "allow_postpayment",
                    "allow_onsite_payment",
                    "postpayment_deadline_hours",
                    "postpayment_window_started_at",
                    "postpayment_preopen_notified_at",
                    "postpayment_decision_required_at",
                    "postpayment_window_schedule_display",
                    "participant_payment_status_display",
                ),
                "description": "Постоплата доступна для платных турниров, кроме однодневных.",
            },
        ),
        (
            "Оплата на корте: история",
            {
                "fields": ("onsite_payment_history_display",),
                "description": "Получение подтверждается отдельно в карточке взноса; вся история сохраняется.",
            },
        ),
        (
            "Очки за места",
            {
                "fields": (
                    "fan_points_r1",
                    "fan_points_r2",
                    "fan_points_sf",
                    "fan_points_final",
                    "fan_points_winner",
                ),
            },
        ),
        ("Формат матча в группах", {"fields": ("match_format",)}),
    )

    def get_queryset(self, request):
        """
        Только турниры «Группы + плей-офф» платформы без клуба-организатора.

        Args:
            request: HTTP-запрос админки.

        Returns:
            QuerySet с ``format=weekend_day`` и ``club`` равным NULL.
        """
        return (
            super()
            .get_queryset(request)
            .filter(format="weekend_day", club__isnull=True)
        )

    def save_model(
        self, request: HttpRequest, obj: Tournament, form: forms.ModelForm, change: bool
    ) -> None:
        obj.format = TournamentFormat.WEEKEND_DAY
        if form.cleaned_data.get("is_free"):
            obj.entry_fee = 0
        if change:
            _preserve_completion_notified_at(obj)
        super().save_model(request, obj, form, change)
        selected = form.cleaned_data.get("allowed_categories") or []
        obj.allowed_categories.all().delete()
        for category in selected:
            TournamentAllowedCategory.objects.create(tournament=obj, category=category)
        _schedule_completion_notify_if_status_completed(obj, form, change)

    class Media:
        css = {"all": ("css/admin_tournament.css",)}
        js = ("js/admin_tournament.js", "js/city_autocomplete.js")


WINNER_SIDE_PLAYER1 = "player1"
WINNER_SIDE_PLAYER2 = "player2"
WINNER_SIDE_TEAM1 = "team1"
WINNER_SIDE_TEAM2 = "team2"


def _count_sets_won(cleaned: dict[str, Any]) -> tuple[int, int]:
    """Подсчитать выигранные сеты у стороны 1 и 2.

    Args:
        cleaned: Очищенные данные формы матча.

    Returns:
        Кортеж (сеты_п1, сеты_п2).
    """
    sets_p1 = 0
    sets_p2 = 0
    for set_index in range(1, 4):
        games_p1 = cleaned.get(f"player1_set{set_index}")
        games_p2 = cleaned.get(f"player2_set{set_index}")
        if games_p1 is None and games_p2 is None:
            continue
        if games_p1 is None or games_p2 is None:
            raise forms.ValidationError(
                f"В {set_index}-м сете укажите геймы обеих сторон или оставьте сет пустым.",
            )
        if games_p1 > games_p2:
            sets_p1 += 1
        elif games_p2 > games_p1:
            sets_p2 += 1
    return sets_p1, sets_p2


def _score_entered(cleaned: dict[str, Any]) -> bool:
    """Проверить, введён ли хотя бы один сет.

    Args:
        cleaned: Очищенные данные формы матча.

    Returns:
        True, если есть хотя бы одно значение счёта.
    """
    return any(
        cleaned.get(f"player{side}_set{set_index}") is not None
        for side in (1, 2)
        for set_index in range(1, 4)
    )


class MatchAdminForm(forms.ModelForm):
    """Упрощённая форма ввода результата матча в админке."""

    winner_side = forms.ChoiceField(
        label="Победитель",
        required=False,
        widget=forms.RadioSelect(attrs={"class": "match-admin-winner-options"}),
        help_text="Выберите победителя из участников этого матча.",
    )

    class Meta:
        model = Match
        fields = [
            "tournament",
            "round_name",
            "deadline",
            "player1",
            "player2",
            "team1",
            "team2",
            "player1_set1",
            "player2_set1",
            "player1_set2",
            "player2_set2",
            "player1_set3",
            "player2_set3",
            "is_nonstandard_score",
            "status",
            "completed_datetime",
            "court",
            "round_index",
            "round_order",
            "is_consolation",
            "tvd_group",
            "tvd_stage",
            "next_match",
            "loser_next_match",
            "placement_min",
            "placement_max",
            "scheduled_datetime",
            "points_player1",
            "points_player2",
            "match_type",
            "rating_status",
            "rating_delta_player1",
            "rating_delta_player2",
        ]

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._preserved_participant_ids = self._load_preserved_participant_ids()
        self.is_doubles_match = bool(
            self.instance.pk and self.instance.team1_id and self.instance.team2_id
        )
        self._configure_winner_side_field()
        self._configure_score_labels()
        self._hide_technical_fields()

    def _load_preserved_participant_ids(self) -> dict[str, int | None]:
        """Запомнить участников матча до clean() — readonly поля не приходят в POST.

        Returns:
            Словарь с ID player1, player2, team1, team2.
        """
        if not self.instance.pk:
            return {}
        return {
            "player1_id": self.instance.player1_id,
            "player2_id": self.instance.player2_id,
            "team1_id": self.instance.team1_id,
            "team2_id": self.instance.team2_id,
        }

    def _resolve_player(self, cleaned: dict[str, Any], side: int) -> Player | None:
        """Вернуть игрока стороны матча из POST или из сохранённого снимка.

        Args:
            cleaned: Очищенные данные формы.
            side: Номер стороны (1 или 2).

        Returns:
            Игрок или None.
        """
        field_name = f"player{side}"
        player = cleaned.get(field_name)
        if player is not None:
            return cast(Player, player)
        player_id = self._preserved_participant_ids.get(f"{field_name}_id")
        if not player_id:
            return None
        return cast(
            Player | None,
            Player.objects.filter(pk=player_id).first(),
        )

    def _resolve_team(
        self, cleaned: dict[str, Any], side: int
    ) -> TournamentTeam | None:
        """Вернуть команду стороны матча из POST или из сохранённого снимка.

        Args:
            cleaned: Очищенные данные формы.
            side: Номер стороны (1 или 2).

        Returns:
            Команда или None.
        """
        field_name = f"team{side}"
        team = cleaned.get(field_name)
        if team is not None:
            return cast(TournamentTeam, team)
        team_id = self._preserved_participant_ids.get(f"{field_name}_id")
        if not team_id:
            return None
        return cast(
            TournamentTeam | None,
            TournamentTeam.objects.filter(pk=team_id).first(),
        )

    def _configure_winner_side_field(self) -> None:
        """Настроить выбор победителя только из участников матча."""
        choices: list[tuple[str, str]] = [("", "— не выбран —")]
        if self.is_doubles_match:
            if self.instance.team1_id:
                choices.append(
                    (WINNER_SIDE_TEAM1, str(self.instance.team1)),
                )
            if self.instance.team2_id:
                choices.append(
                    (WINNER_SIDE_TEAM2, str(self.instance.team2)),
                )
            if self.instance.winner_team_id == self.instance.team1_id:
                self.fields["winner_side"].initial = WINNER_SIDE_TEAM1
            elif self.instance.winner_team_id == self.instance.team2_id:
                self.fields["winner_side"].initial = WINNER_SIDE_TEAM2
        else:
            if self.instance.player1_id:
                choices.append(
                    (WINNER_SIDE_PLAYER1, str(self.instance.player1)),
                )
            if self.instance.player2_id:
                choices.append(
                    (WINNER_SIDE_PLAYER2, str(self.instance.player2)),
                )
            if self.instance.winner_id == self.instance.player1_id:
                self.fields["winner_side"].initial = WINNER_SIDE_PLAYER1
            elif self.instance.winner_id == self.instance.player2_id:
                self.fields["winner_side"].initial = WINNER_SIDE_PLAYER2

        self.fields["winner_side"].choices = choices
        if len(choices) <= 1:
            self.fields["winner_side"].help_text = (
                "У матча не назначены оба участника — победителя выбрать нельзя."
            )

    def _configure_score_labels(self) -> None:
        """Понятные подписи для счёта по сетам."""
        side1 = (
            str(self.instance.team1)
            if self.is_doubles_match and self.instance.team1_id
            else str(self.instance.player1) if self.instance.player1_id else "Сторона 1"
        )
        side2 = (
            str(self.instance.team2)
            if self.is_doubles_match and self.instance.team2_id
            else str(self.instance.player2) if self.instance.player2_id else "Сторона 2"
        )
        for set_index in range(1, 4):
            self.fields[f"player1_set{set_index}"].label = (
                f"{side1} — {set_index}-й сет"
            )
            self.fields[f"player2_set{set_index}"].label = (
                f"{side2} — {set_index}-й сет"
            )
            self.fields[f"player1_set{set_index}"].help_text = ""
            self.fields[f"player2_set{set_index}"].help_text = ""

    def _hide_technical_fields(self) -> None:
        """Скрыть служебные поля, не нужные при вводе результата."""
        for field_name in (
            "rating_delta_player1",
            "rating_delta_player2",
        ):
            if field_name in self.fields:
                self.fields[field_name].widget = forms.HiddenInput()

    def clean(self) -> dict[str, Any]:
        """Проверить счёт, победителя и автоматически завершить матч.

        Returns:
            Очищенные данные формы.

        Raises:
            ValidationError: При несогласованном или неполном результате.
        """
        cleaned = cast(dict[str, Any], super().clean())
        winner_side = cleaned.get("winner_side") or ""
        has_score = _score_entered(cleaned)
        was_completed = self.instance.status in (
            Match.MatchStatus.COMPLETED,
            Match.MatchStatus.WALKOVER,
        )

        if winner_side and not has_score:
            raise forms.ValidationError(
                "Укажите счёт по сетам для выбранного победителя.",
            )

        if not has_score:
            if winner_side:
                raise forms.ValidationError("Укажите счёт по сетам.")
            if was_completed and self.instance.winner_id:
                raise forms.ValidationError(
                    "Нельзя очистить счёт у уже завершённого матча. "
                    "Введите новый результат целиком.",
                )
            return cleaned

        if cleaned.get("player1_set1") is None or cleaned.get("player2_set1") is None:
            raise forms.ValidationError(
                "Для завершения матча укажите счёт первого сета (геймы обеих сторон).",
            )

        if cleaned.get("is_nonstandard_score"):
            if not winner_side:
                raise forms.ValidationError(
                    "Для нестандартного счёта выберите победителя.",
                )
            from .score_validation import (
                ProposalValidationError,
                validate_match_score,
            )

            scores = [
                (cleaned.get(f"player1_set{i}"), cleaned.get(f"player2_set{i}"))
                for i in (1, 2, 3)
            ]
            try:
                validate_match_score(
                    Match(
                        tournament=cleaned.get("tournament"),
                        match_type=cleaned.get("match_type")
                        or Match.MatchType.TOURNAMENT,
                    ),
                    scores,
                    allow_nonstandard=True,
                )
            except ProposalValidationError as exc:
                raise forms.ValidationError(str(exc)) from exc
            cleaned["_finalize_match"] = True
            return cleaned

        sets_p1, sets_p2 = _count_sets_won(cleaned)
        if sets_p1 == sets_p2:
            raise forms.ValidationError(
                "По введённому счёту нельзя определить победителя. "
                "Проверьте геймы в сетах.",
            )

        if not winner_side:
            if self.is_doubles_match:
                winner_side = (
                    WINNER_SIDE_TEAM1 if sets_p1 > sets_p2 else WINNER_SIDE_TEAM2
                )
            else:
                winner_side = (
                    WINNER_SIDE_PLAYER1 if sets_p1 > sets_p2 else WINNER_SIDE_PLAYER2
                )
            cleaned["winner_side"] = winner_side

        if not winner_side:
            raise forms.ValidationError("Выберите победителя.")

        if self.is_doubles_match:
            team1 = self._resolve_team(cleaned, 1)
            team2 = self._resolve_team(cleaned, 2)
            winner_team = team1 if winner_side == WINNER_SIDE_TEAM1 else team2
            if winner_team is None:
                raise forms.ValidationError("Выберите победившую команду.")
            winner_won_more = (
                winner_side == WINNER_SIDE_TEAM1 and sets_p1 > sets_p2
            ) or (winner_side == WINNER_SIDE_TEAM2 and sets_p2 > sets_p1)
        else:
            player1 = self._resolve_player(cleaned, 1)
            player2 = self._resolve_player(cleaned, 2)
            winner = player1 if winner_side == WINNER_SIDE_PLAYER1 else player2
            if winner is None:
                raise forms.ValidationError("Выберите победителя из участников матча.")
            winner_won_more = (
                winner_side == WINNER_SIDE_PLAYER1 and sets_p1 > sets_p2
            ) or (winner_side == WINNER_SIDE_PLAYER2 and sets_p2 > sets_p1)

        if not winner_won_more:
            raise forms.ValidationError(
                "Счёт не соответствует выбранному победителю. "
                "Проверьте геймы в сетах и выбор победителя.",
            )

        cleaned["_finalize_match"] = True
        return cleaned

    def save(self, commit: bool = True) -> Match:
        """Сохранить матч и записать победителя из winner_side.

        Args:
            commit: Сохранять ли объект в БД.

        Returns:
            Экземпляр Match.
        """
        instance = cast(Match, super().save(commit=False))

        for field_name, field_id in self._preserved_participant_ids.items():
            if field_id and not getattr(instance, field_name):
                setattr(instance, field_name, field_id)

        winner_side = self.cleaned_data.get("winner_side")
        if winner_side == WINNER_SIDE_PLAYER1:
            instance.winner_id = instance.player1_id
            instance.winner_team = None
        elif winner_side == WINNER_SIDE_PLAYER2:
            instance.winner_id = instance.player2_id
            instance.winner_team = None
        elif winner_side == WINNER_SIDE_TEAM1:
            instance.winner_team_id = instance.team1_id
            if instance.team1_id:
                instance.winner_id = (
                    TournamentTeam.objects.filter(pk=instance.team1_id)
                    .values_list("player1_id", flat=True)
                    .first()
                )
        elif winner_side == WINNER_SIDE_TEAM2:
            instance.winner_team_id = instance.team2_id
            if instance.team2_id:
                instance.winner_id = (
                    TournamentTeam.objects.filter(pk=instance.team2_id)
                    .values_list("player1_id", flat=True)
                    .first()
                )

        if self.cleaned_data.get("_finalize_match"):
            instance.status = Match.MatchStatus.COMPLETED
            if not instance.completed_datetime:
                instance.completed_datetime = timezone.now()
            if instance.rating_status == Match.RatingCalcStatus.NOT_APPLICABLE:
                instance.rating_status = Match.RatingCalcStatus.PENDING

        if commit:
            instance.save()
            self.save_m2m()
        return instance


class SparringMatchAdminForm(forms.ModelForm):
    """Полное управление датами, участниками, статусом и результатом спарринга."""

    class Meta:
        model = Match
        fields = "__all__"

    def clean(self) -> dict[str, Any]:
        """Проверить победителя и исключить турнирный контекст спарринга."""
        cleaned = cast(dict[str, Any], super().clean())
        if cleaned.get("tournament"):
            raise ValidationError("Спарринговый матч не должен относиться к турниру.")
        winner = cleaned.get("winner")
        participants = [
            cleaned.get(name) for name in ("player1", "player2", "partner1", "partner2")
        ]
        players = [player for player in participants if player is not None]
        if len(set(players)) != len(players):
            raise ValidationError(
                "Один игрок не может занимать несколько мест в матче."
            )
        if winner and winner not in players:
            raise ValidationError("Победителем должен быть участник матча.")
        if (
            cleaned.get("is_nonstandard_score")
            and cleaned.get("status") == Match.MatchStatus.COMPLETED
        ):
            from .score_validation import ProposalValidationError, validate_match_score

            scores = [
                (cleaned.get(f"player1_set{i}"), cleaned.get(f"player2_set{i}"))
                for i in (1, 2, 3)
            ]
            try:
                validate_match_score(
                    Match(match_type=Match.MatchType.SPARRING),
                    scores,
                    allow_nonstandard=True,
                )
            except ProposalValidationError as exc:
                raise ValidationError(str(exc)) from exc
            if not winner:
                raise ValidationError("Для нестандартного счёта выберите победителя.")
            return cleaned
        if cleaned.get("status") == Match.MatchStatus.COMPLETED:
            from .score_validation import ProposalValidationError, validate_match_score

            scores = [
                (cleaned.get(f"player1_set{i}"), cleaned.get(f"player2_set{i}"))
                for i in (1, 2, 3)
            ]
            try:
                validate_match_score(Match(match_type=Match.MatchType.SPARRING), scores)
            except ProposalValidationError as exc:
                raise ValidationError(str(exc)) from exc
            sets1, sets2 = _count_sets_won(cleaned)
            if not winner:
                if sets1 == sets2:
                    return cleaned
                raise ValidationError("Для завершённого матча выберите победителя.")
            winner_on_side1 = winner in (
                cleaned.get("player1"),
                cleaned.get("partner1"),
            )
            if sets1 == sets2 or winner_on_side1 != (sets1 > sets2):
                raise ValidationError("Счёт не соответствует выбранному победителю.")
        return cleaned


class SparringDeadlineExtensionInline(admin.TabularInline):
    """Неизменяемая история продлений, использованных участниками."""

    model = SparringDeadlineExtension
    extra = 0
    fields = ("player", "old_deadline", "new_deadline", "created_at")
    readonly_fields = fields
    can_delete = False

    def has_add_permission(
        self, request: HttpRequest, obj: Match | None = None
    ) -> bool:
        """Запретить ручное добавление использованных продлений."""
        return False


@admin.register(Match)
class MatchAdmin(admin.ModelAdmin):
    """Admin for Match model."""

    form = MatchAdminForm
    change_list_template = "admin/tournaments/base_changelist.html"
    change_form_template = "admin/tournaments/match/change_form.html"
    list_display = (
        "match_type",
        "tournament",
        "round_name",
        "round_index",
        "round_order",
        "is_consolation",
        "player1",
        "player2",
        "team1",
        "team2",
        "score_display",
        "winner",
        "status",
        "deadline",
    )
    list_filter = (
        "match_type",
        "status",
        "is_consolation",
        "tournament__city",
        "tournament",
    )
    search_fields = (
        "player1__user__first_name",
        "player1__user__last_name",
        "player2__user__first_name",
        "player2__user__last_name",
    )
    raw_id_fields = (
        "player1",
        "player2",
        "partner1",
        "partner2",
        "winner",
        "sparring_response",
        "sparring_team_request",
        "team1",
        "team2",
        "court",
        "next_match",
        "loser_next_match",
        "tvd_group",
    )
    date_hierarchy = "scheduled_datetime"

    _RESULT_FIELDSET = (
        "Результат",
        {
            "fields": (
                "winner_side",
                ("player1_set1", "player2_set1"),
                ("player1_set2", "player2_set2"),
                ("player1_set3", "player2_set3"),
                "is_nonstandard_score",
            ),
            "description": (
                "Введите счёт и выберите победителя из участников матча. "
                "Отметьте «Нестандартный счёт», если матч остановлен по времени "
                "и счёт не доигран. При сохранении матч автоматически получит "
                "статус «Завершён», обновится рейтинг и статистика игроков."
            ),
        },
    )

    _ADVANCED_FIELDSET = (
        "Служебные поля",
        {
            "classes": ("collapse",),
            "fields": (
                "court",
                "round_index",
                "round_order",
                "is_consolation",
                "tvd_group",
                "tvd_stage",
                "next_match",
                "loser_next_match",
                "placement_min",
                "placement_max",
                "scheduled_datetime",
                "match_type",
                "status",
                "completed_datetime",
                "points_player1",
                "points_player2",
                "rating_status",
                "rating_delta_player1",
                "rating_delta_player2",
            ),
        },
    )

    _ADD_FIELDSETS = (
        (
            "Матч",
            {
                "fields": (
                    "tournament",
                    "court",
                    "round_name",
                    "round_index",
                    "round_order",
                    "is_consolation",
                    "player1",
                    "player2",
                    "team1",
                    "team2",
                    "deadline",
                    "scheduled_datetime",
                    "status",
                ),
            },
        ),
        _RESULT_FIELDSET,
        _ADVANCED_FIELDSET,
    )

    def get_form(
        self,
        request: HttpRequest,
        obj: Match | None = None,
        change: bool = False,
        **kwargs: Any,
    ) -> type[forms.ModelForm]:
        """Выбрать полную форму только для спаррингового матча."""
        if obj is not None and obj.is_sparring():
            kwargs["form"] = SparringMatchAdminForm
        return cast(
            type[forms.ModelForm],
            super().get_form(request, obj, change=change, **kwargs),
        )

    def get_inlines(
        self, request: HttpRequest, obj: Match | None = None
    ) -> tuple[type[admin.TabularInline], ...]:
        """Показать историю продлений только у спаррингов."""
        return (
            (SparringDeadlineExtensionInline,)
            if obj is not None and obj.is_sparring()
            else ()
        )

    def save_model(
        self,
        request: HttpRequest,
        obj: Match,
        form: forms.ModelForm,
        change: bool,
    ) -> None:
        """Сбросить уведомление при переносе и пересчитать изменённый спарринг."""
        if change and obj.is_sparring():
            from .sparring_deadlines import prepare_admin_sparring_save

            prepare_admin_sparring_save(obj, set(form.changed_data))
        super().save_model(request, obj, form, change)

    def get_fieldsets(
        self,
        request: Any,
        obj: Match | None = None,
    ) -> tuple[Any, ...]:
        """Вернуть набор полей для создания или редактирования матча.

        Args:
            request: HTTP-запрос админки.
            obj: Редактируемый матч или None при создании.

        Returns:
            Кортеж fieldsets Django admin.
        """
        if obj is not None and obj.is_sparring():
            return (
                (
                    "Спарринговый матч",
                    {
                        "fields": (
                            "match_type",
                            "sport",
                            "court",
                            "round_name",
                            "deadline",
                            "scheduled_datetime",
                            "status",
                            "completed_datetime",
                        )
                    },
                ),
                (
                    "Участники",
                    {"fields": ("player1", "partner1", "player2", "partner2")},
                ),
                (
                    "Результат",
                    {
                        "fields": (
                            "winner",
                            ("player1_set1", "player2_set1"),
                            ("player1_set2", "player2_set2"),
                            ("player1_set3", "player2_set3"),
                            "walkover_no_show_side1",
                            "walkover_no_show_side2",
                        )
                    },
                ),
                (
                    "Служебные поля",
                    {
                        "classes": ("collapse",),
                        "fields": (
                            "sparring_response",
                            "sparring_team_request",
                            "deadline_overdue_notified_at",
                            "rating_status",
                            "rating_delta_player1",
                            "rating_delta_player2",
                            "points_player1",
                            "points_player2",
                        ),
                    },
                ),
            )
        if obj is None:
            return self._ADD_FIELDSETS

        match_fields: list[str] = [
            "tournament",
            "round_name",
            "deadline",
        ]
        if obj.team1_id and obj.team2_id:
            match_fields.extend(["team1", "team2"])
        else:
            match_fields.extend(["player1", "player2"])

        return (
            (
                "Матч",
                {"fields": tuple(match_fields)},
            ),
            self._RESULT_FIELDSET,
            self._ADVANCED_FIELDSET,
        )

    def get_readonly_fields(
        self,
        request: Any,
        obj: Match | None = None,
    ) -> tuple[str, ...]:
        """Заблокировать участников и контекст турнира при редактировании.

        Args:
            request: HTTP-запрос админки.
            obj: Редактируемый матч или None при создании.

        Returns:
            Имена полей только для чтения.
        """
        if obj is not None and obj.is_sparring():
            return (
                "match_type",
                "rating_status",
                "rating_delta_player1",
                "rating_delta_player2",
                "points_player1",
                "points_player2",
            )
        if obj is None:
            return ()
        readonly: list[str] = [
            "tournament",
            "round_name",
            "deadline",
            "status",
            "completed_datetime",
            "points_player1",
            "points_player2",
            "rating_status",
            "rating_delta_player1",
            "rating_delta_player2",
        ]
        if obj.team1_id and obj.team2_id:
            readonly.extend(["team1", "team2"])
        else:
            readonly.extend(["player1", "player2"])
        return tuple(readonly)


@admin.register(HeadToHead)
class HeadToHeadAdmin(admin.ModelAdmin):
    """Admin for HeadToHead model."""

    change_list_template = "admin/tournaments/base_changelist.html"
    change_form_template = "admin/tournaments/base_change_form.html"
    list_display = ("player1", "player1_wins", "player2_wins", "player2")
    raw_id_fields = ("player1", "player2")


@admin.register(SeasonRating)
class SeasonRatingAdmin(admin.ModelAdmin):
    """Admin for SeasonRating model."""

    change_list_template = "admin/tournaments/base_changelist.html"
    change_form_template = "admin/tournaments/base_change_form.html"
    list_display = ("player", "season", "category", "points", "rank")
    list_filter = ("season", "category")
    search_fields = ("player__user__first_name", "player__user__last_name")
    raw_id_fields = ("player",)
    list_editable = ("points", "rank")


class MatchResultProposalAdminForm(forms.ModelForm):
    """Форма предложения результата с понятными подписями для счёта."""

    class Meta:
        model = MatchResultProposal
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["player1_set1"].label = "Игрок 1 — 1‑й сет (геймы)"
        self.fields["player2_set1"].label = "Игрок 2 — 1‑й сет (геймы)"
        self.fields["player1_set2"].label = "Игрок 1 — 2‑й сет (геймы)"
        self.fields["player2_set2"].label = "Игрок 2 — 2‑й сет (геймы)"
        self.fields["player1_set3"].label = "Игрок 1 — 3‑й сет (геймы)"
        self.fields["player2_set3"].label = "Игрок 2 — 3‑й сет (геймы)"


@admin.register(MatchResultProposal)
class MatchResultProposalAdmin(admin.ModelAdmin):
    """Admin for match proposals. При смене статуса на «Подтверждено» результат автоматически применяется к матчу."""

    form = MatchResultProposalAdminForm
    change_list_template = "admin/tournaments/base_changelist.html"
    change_form_template = "admin/tournaments/base_change_form.html"
    list_display = ("match", "proposer", "result", "status", "created_at")
    list_filter = ("status", "result")
    search_fields = ("match__tournament__name", "proposer__user__email")
    actions = [accept_proposal_action]
    raw_id_fields = ("match", "proposer")

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "match",
                    "proposer",
                    "result",
                    "is_nonstandard_score",
                    "status",
                )
            },
        ),
        (
            "Предложенный счёт по сетам",
            {
                "fields": (
                    ("player1_set1", "player2_set1"),
                    ("player1_set2", "player2_set2"),
                    ("player1_set3", "player2_set3"),
                ),
                "description": "Игрок 1 и Игрок 2 — первая и вторая сторона в матче. Геймы в 1‑м, 2‑м и 3‑м сете.",
            },
        ),
    )


@admin.register(TournamentPlayerResult)
class TournamentPlayerResultAdmin(admin.ModelAdmin):
    """Результаты игроков в турнире (раунд вылета или итоговое место)."""

    change_list_template = "admin/tournaments/base_changelist.html"
    change_form_template = "admin/tournaments/base_change_form.html"
    list_display = (
        "tournament",
        "player",
        "place",
        "round_eliminated",
        "fan_points",
        "is_consolation",
    )
    list_filter = ("tournament", "round_eliminated", "is_consolation")
    search_fields = (
        "tournament__name",
        "player__user__first_name",
        "player__user__last_name",
        "player__user__email",
    )
    list_select_related = ("tournament", "player__user")
    raw_id_fields = ("tournament", "player")


@admin.register(TVDGroup)
class TVDGroupAdmin(admin.ModelAdmin):
    """Группы турнира «Группы + плей-офф». Участников можно редактировать ниже."""

    change_list_template = "admin/tournaments/base_changelist.html"
    change_form_template = "admin/tournaments/base_change_form.html"
    list_display = ("tournament", "name", "order", "is_completed")
    list_filter = ("tournament", "is_completed")
    ordering = ("tournament", "order")
    inlines = [TVDGroupMemberInline]
    raw_id_fields = ("tournament",)


@admin.register(TVDGroupMember)
class TVDGroupMemberAdmin(admin.ModelAdmin):
    """Участник группы (ручное редактирование мест и статистики)."""

    change_list_template = "admin/tournaments/base_changelist.html"
    change_form_template = "admin/tournaments/base_change_form.html"
    list_display = (
        "group",
        "player",
        "seed",
        "wins",
        "losses",
        "games_won",
        "games_lost",
        "final_place",
    )
    list_filter = ("group__tournament",)
    search_fields = ("player__user__first_name", "player__user__last_name")
    raw_id_fields = ("group", "player")


@admin.register(SeasonPoints)
class SeasonPointsAdmin(admin.ModelAdmin):
    """Админка для сезонных очков игроков текущего сезона."""

    change_list_template = "admin/tournaments/base_changelist.html"
    change_form_template = "admin/tournaments/base_change_form.html"
    list_display = (
        "player",
        "player_city_display",
        "current_season_points",
        "season_badge_display",
        "player_profile_link",
        "updated_at",
    )
    list_filter = ("season_name", "season_year", "player__city")
    search_fields = (
        "player__user__first_name",
        "player__user__last_name",
        "player__user__email",
    )
    list_select_related = ("player__user",)
    raw_id_fields = ("player",)
    readonly_fields = ("updated_at",)
    ordering = ("-current_season_points", "-season_year", "-season_name")

    @admin.display(description="Город")
    def player_city_display(self, obj: SeasonPoints) -> str:
        """Показать город игрока."""
        return obj.player.city or "—"

    @admin.display(description="Сезон")
    def season_badge_display(self, obj: SeasonPoints) -> str:
        """Компактный бейдж текущего сезона."""
        if not obj.season_name and not obj.season_year:
            return "—"
        return str(
            format_html(
                '<span class="tws-pill tws-pill--blue">{} {}</span>',
                obj.season_name or "Сезон",
                obj.season_year or "",
            )
        )

    @admin.display(description="Профиль игрока")
    def player_profile_link(self, obj: SeasonPoints) -> str:
        """Прямой переход в карточку игрока."""
        url = reverse("admin:users_player_change", args=[obj.player_id])
        return str(format_html('<a href="{}">Профиль игрока →</a>', url))


@admin.register(SeasonArchive)
class SeasonArchiveAdmin(admin.ModelAdmin):
    """Зал славы (архив итоговых мест и очков завершённых сезонов)."""

    change_list_template = "admin/tournaments/seasonarchive/change_list.html"
    change_form_template = "admin/tournaments/base_change_form.html"
    list_display = (
        "rank_medal_display",
        "player_profile_display",
        "player_city_display",
        "sport",
        "season_period_display",
        "points_badge_display",
        "archived_at",
    )
    list_display_links = None
    list_filter = ("season_year", "season_name", "sport")
    search_fields = (
        "player__user__first_name",
        "player__user__last_name",
        "player__user__email",
        "player__city",
    )
    list_select_related = ("player__user",)
    readonly_fields = (
        "player",
        "sport",
        "season_name",
        "season_year",
        "final_points",
        "final_rank",
        "archived_at",
    )
    ordering = ("-season_year", "-season_name", "sport", "final_rank", "-final_points")
    actions = None

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Архив сезонов формируется автоматически при закрытии сезона."""
        return False

    def has_change_permission(
        self, request: HttpRequest, obj: SeasonArchive | None = None
    ) -> bool:
        """Запретить редактирование архивных итогов сезонов из админки."""
        return False

    @admin.display(description="Место", ordering="final_rank")
    def rank_medal_display(self, obj: SeasonArchive) -> str:
        """Отобразить итоговое место в виде медального бейджа."""
        rank = obj.final_rank
        if rank == 1:
            return str(
                mark_safe('<span class="tws-pill tws-pill--gold">1 место</span>')
            )
        if rank == 2:
            return str(
                mark_safe('<span class="tws-pill tws-pill--silver">2 место</span>')
            )
        if rank == 3:
            return str(
                mark_safe('<span class="tws-pill tws-pill--bronze">3 место</span>')
            )
        if rank:
            return str(
                format_html('<span class="tws-pill tws-pill--neutral">#{}</span>', rank)
            )
        return "—"

    @admin.display(description="Игрок", ordering="player__user__last_name")
    def player_profile_display(self, obj: SeasonArchive) -> str:
        """Ссылка сразу в карточку игрока вместо растянутой сырой формы архивной записи."""
        url = reverse("admin:users_player_change", args=[obj.player_id])
        return str(
            format_html(
                '<a href="{}" style="font-weight:600;">{}</a>',
                url,
                str(obj.player),
            )
        )

    @admin.display(description="Город", ordering="player__city")
    def player_city_display(self, obj: SeasonArchive) -> str:
        """Город игрока в архиве сезона."""
        return obj.player.city or "—"

    @admin.display(description="Сезон", ordering="-season_year")
    def season_period_display(self, obj: SeasonArchive) -> str:
        """Название и год завершённого сезона."""
        return f"{obj.season_name} {obj.season_year}"

    @admin.display(description="Очки сезона", ordering="-final_points")
    def points_badge_display(self, obj: SeasonArchive) -> str:
        """Набранные за сезон очки."""
        return str(format_html("<strong>{}</strong> очк.", obj.final_points))

    def changelist_view(
        self,
        request: HttpRequest,
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        """Собрать карточки подиумов завершённых сезонов над таблицей Зала славы."""
        selected_year = (request.GET.get("season_year") or "").strip()
        selected_name = (request.GET.get("season_name") or "").strip()
        selected_sport = (
            request.GET.get("sport__exact") or request.GET.get("sport") or ""
        ).strip()

        base_url = reverse("admin:tournaments_seasonarchive_changelist")
        sport_labels = dict(Sport.choices)

        season_groups = list(
            SeasonArchive.objects.values("season_year", "season_name", "sport")
            .annotate(players_count=Count("id"))
            .order_by("-season_year", "-season_name", "sport")[:12]
        )
        cards: list[dict[str, Any]] = []
        for group in season_groups:
            year = group["season_year"]
            s_name = group["season_name"]
            s_sport = group["sport"]
            leaders_qs = (
                SeasonArchive.objects.filter(
                    season_year=year,
                    season_name=s_name,
                    sport=s_sport,
                )
                .select_related("player__user")
                .order_by("final_rank", "-final_points")[:3]
            )
            podium = [
                {
                    "rank": leader.final_rank or idx,
                    "player_name": str(leader.player),
                    "points": leader.final_points,
                }
                for idx, leader in enumerate(leaders_qs, start=1)
            ]
            is_filtered = (
                selected_year == str(year)
                and selected_name == str(s_name)
                and (not selected_sport or selected_sport == str(s_sport))
            )
            query = urlencode(
                {
                    "season_year": year,
                    "season_name": s_name,
                    "sport__exact": s_sport,
                }
            )
            cards.append(
                {
                    "season_year": year,
                    "season_name": s_name,
                    "sport": s_sport,
                    "sport_label": sport_labels.get(s_sport, s_sport),
                    "players_count": group["players_count"],
                    "podium": podium,
                    "is_filtered": is_filtered,
                    "filter_url": f"{base_url}?{query}",
                }
            )

        context = dict(extra_context or {})
        context["season_archive_cards"] = cards
        context["has_active_season_filter"] = bool(
            selected_year or selected_name or selected_sport
        )
        return super().changelist_view(request, extra_context=context)
