"""Настройка единого раздела админки «CRM-тренировки»."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, cast

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import models
from django.db.models import Count, DecimalField, Q, QuerySet, Sum, Value
from django.db.models.functions import Coalesce
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.loader import render_to_string
from django.template.response import TemplateResponse
from django.urls import URLPattern, path, reverse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.decorators import method_decorator
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.views.decorators.http import require_http_methods, require_POST

from apps.core.contact_utils import normalize_russian_phone
from apps.training.coach_defaults import coach_defaults_from_user
from apps.users.models import Player, User

from .billing_services import get_active_coach_subscription, get_coach_access_status
from .crm_services import (
    build_client_search_query,
    create_quick_crm_session,
    log_crm_client_contact,
    player_defaults_for_crm_client,
    sync_all_unlinked_enrollments,
    sync_enrollment_to_crm_client,
)
from .enrollment_services import (
    available_coaches,
    distribute_enrollment,
    is_enrollment_admin,
)
from .forms import (
    AdminTrainingForm,
    CoachAdminForm,
    CoachApplicationAdminForm,
    TrainingCRMClientAdminForm,
)
from .models import (
    Coach,
    CoachApplication,
    CoachApplicationStatus,
    CoachBillingSettings,
    CoachSubscription,
    CoachSubscriptionStatus,
    CoachTariffPlan,
    Training,
    TrainingCRMClient,
    TrainingCRMClientSource,
    TrainingCRMClientStatus,
    TrainingCRMContactActionType,
    TrainingCRMPaymentStatus,
    TrainingCRMSession,
    TrainingCRMSessionStatus,
    TrainingEnrollment,
    TrainingType,
)

logger = logging.getLogger(__name__)


def _html(template_str: str, *args: Any, **kwargs: Any) -> str:
    """Обёртка над ``format_html`` / ``mark_safe`` со строгим возвращаемым типом ``str``."""
    if not args and not kwargs:
        return cast(str, mark_safe(template_str))
    return cast(str, format_html(template_str, *args, **kwargs))


# ---------------------------------------------------------------------------
# Единая база клиентов тренировок (с сайта и сторонних площадок)
# ---------------------------------------------------------------------------


@admin.action(description="Статус: Постоянный клиент")
def mark_crm_clients_active(
    modeladmin: admin.ModelAdmin[Any],
    request: HttpRequest,
    queryset: QuerySet[TrainingCRMClient],
) -> None:
    """Перевести выбранных клиентов в статус «Постоянный клиент»."""
    updated = queryset.update(
        status=TrainingCRMClientStatus.ACTIVE,
        updated_at=timezone.now(),
    )
    messages.success(request, f"Обновлён статус клиентов: {updated}.")


@admin.action(description="Напомнить связаться сегодня")
def schedule_crm_clients_today(
    modeladmin: admin.ModelAdmin[Any],
    request: HttpRequest,
    queryset: QuerySet[TrainingCRMClient],
) -> None:
    """Назначить дату следующего контакта на сегодня."""
    today = timezone.localdate()
    updated = queryset.update(next_contact_date=today, updated_at=timezone.now())
    messages.success(request, f"Напоминание на сегодня установлено для {updated} кл.")


@admin.action(description="Напомнить связаться через 7 дней")
def schedule_crm_clients_in_week(
    modeladmin: admin.ModelAdmin[Any],
    request: HttpRequest,
    queryset: QuerySet[TrainingCRMClient],
) -> None:
    """Назначить дату следующего контакта через неделю."""
    target = timezone.localdate() + timedelta(days=7)
    updated = queryset.update(next_contact_date=target, updated_at=timezone.now())
    messages.success(request, f"Контакт через 7 дней установлен для {updated} кл.")


@admin.register(TrainingCRMClient)
class TrainingCRMClientAdmin(admin.ModelAdmin):
    """Управление единой клиентской базой тренировок."""

    form = TrainingCRMClientAdminForm
    change_list_template = "admin/training/trainingcrmclient/change_list.html"
    change_form_template = "admin/training/trainingcrmclient/change_form.html"

    class Media:
        js = ("js/city_autocomplete.js", "js/admin_training_crm_client.js")

    list_display = (
        "client_card_col",
        "contacts_col",
        "source_badge_col",
        "assigned_coach",
        "sessions_summary_col",
        "status",
        "next_contact_date",
    )
    list_display_links = None
    list_editable = ("status", "next_contact_date")
    list_filter = (
        "status",
        "source",
        "sport",
        "assigned_coach",
        "skill_level",
        "city",
    )
    search_fields = (
        "full_name",
        "phone",
        "whatsapp",
        "telegram",
        "email",
        "city",
        "notes",
        "source_details",
    )
    raw_id_fields = ("player", "preferred_court")
    readonly_fields = ("created_by", "last_contacted_at", "created_at", "updated_at")
    actions = [
        mark_crm_clients_active,
        schedule_crm_clients_today,
        schedule_crm_clients_in_week,
    ]

    fieldsets = (
        (
            "Клиент и площадка обращения",
            {
                "fields": (
                    "full_name",
                    "player",
                    "source",
                    "source_details",
                    "status",
                    "assigned_coach",
                )
            },
        ),
        (
            "Контакты для связи",
            {
                "fields": (
                    "phone",
                    "whatsapp",
                    "telegram",
                    "max_contact",
                    "email",
                )
            },
        ),
        (
            "Спорт, уровень и удобные корты",
            {
                "fields": (
                    "sports",
                    "skill_level",
                    "city",
                    "preferred_court",
                    "preferred_location_note",
                )
            },
        ),
        (
            "Сопровождение и заметки тренера",
            {
                "fields": (
                    "next_contact_date",
                    "last_contacted_at",
                    "notes",
                    "created_by",
                    "created_at",
                    "updated_at",
                )
            },
        ),
    )

    def get_queryset(self, request: HttpRequest) -> QuerySet[TrainingCRMClient]:
        """Предзагрузить связи и счётчики занятий для быстрого рендера таблицы."""
        return (
            super()
            .get_queryset(request)
            .select_related("player__user", "assigned_coach", "preferred_court")
            .annotate(
                sessions_total_cnt=Count("sessions", distinct=True),
                sessions_completed_cnt=Count(
                    "sessions",
                    filter=Q(sessions__status=TrainingCRMSessionStatus.COMPLETED),
                    distinct=True,
                ),
            )
        )

    def get_search_results(
        self,
        request: HttpRequest,
        queryset: QuerySet[TrainingCRMClient],
        search_term: str,
    ) -> tuple[QuerySet[TrainingCRMClient], bool]:
        """Регистронезависимый поиск по кириллице, телефонам и никам Telegram."""
        cleaned = (search_term or "").strip()
        if not cleaned:
            return queryset, False
        return queryset.filter(build_client_search_query(cleaned)), False

    @admin.display(description="Клиент", ordering="full_name")
    def client_card_col(self, obj: TrainingCRMClient) -> str:
        """Имя клиента, город, уровень и индикатор привязки к сайту."""
        url = reverse("admin:training_trainingcrmclient_change", args=[obj.pk])
        badges: list[str] = []
        if obj.city:
            badges.append(obj.city)
        skill = obj.effective_skill_display
        if skill:
            badges.append(skill)
        if obj.player_id:
            badges.append("Аккаунт на сайте")
        meta = " · ".join(badges)
        if meta:
            return _html(
                '<div class="tcrm-client-cell">'
                '<a href="{}" class="tcrm-client-name" title="{}">{}</a>'
                '<span class="tcrm-client-meta" title="{}">{}</span>'
                "</div>",
                url,
                obj.full_name,
                obj.full_name,
                meta,
                meta,
            )
        return _html(
            '<a href="{}" class="tcrm-client-name" title="{}">{}</a>',
            url,
            obj.full_name,
            obj.full_name,
        )

    @admin.display(description="Связаться")
    def contacts_col(self, obj: TrainingCRMClient) -> str:
        """Показать телефон и кнопки перехода в мессенджеры в один клик."""
        chips: list[str] = []
        if obj.effective_phone:
            if obj.phone_url:
                chips.append(
                    format_html(
                        '<a href="{}" class="tcrm-btn tcrm-btn--sm tcrm-btn--call">{}</a>',
                        obj.phone_url,
                        obj.phone_display,
                    )
                )
            else:
                chips.append(
                    format_html(
                        '<span class="tcrm-chip tcrm-chip--invalid" title="{}">{}</span>',
                        "Номер сохранён, но формат не распознан: проверьте, "
                        "что цифр 10 (без кода страны) или 11 (с 7/8). "
                        "Звонок в один клик для такого номера недоступен.",
                        obj.phone_display,
                    )
                )
        if obj.telegram_url:
            chips.append(
                format_html(
                    '<a href="{}" class="tcrm-btn tcrm-btn--sm" '
                    'target="_blank" rel="noopener">TG</a>',
                    obj.telegram_url,
                )
            )
        if obj.whatsapp_url:
            chips.append(
                format_html(
                    '<a href="{}" class="tcrm-btn tcrm-btn--sm" '
                    'target="_blank" rel="noopener">WA</a>',
                    obj.whatsapp_url,
                )
            )
        if obj.max_url:
            chips.append(
                format_html(
                    '<a href="{}" class="tcrm-btn tcrm-btn--sm" '
                    'target="_blank" rel="noopener">MAX</a>',
                    obj.max_url,
                )
            )
        if not chips:
            if obj.effective_email:
                return _html(
                    '<a href="mailto:{}" class="tcrm-btn tcrm-btn--sm">{}</a>',
                    obj.effective_email,
                    obj.effective_email,
                )
            return "—"
        rendered = mark_safe("".join(chips))
        return _html('<div class="tcrm-chip-row">{}</div>', rendered)

    @admin.display(description="Площадка", ordering="source")
    def source_badge_col(self, obj: TrainingCRMClient) -> str:
        """Источник клиента и уточнение канала."""
        tone = (
            "tcrm-pill--blue"
            if obj.source == TrainingCRMClientSource.SITE
            else "tcrm-pill--neutral"
        )
        if obj.source_details:
            return _html(
                '<div class="tcrm-source-cell">'
                '<span class="tcrm-pill {}">{}</span>'
                '<small class="tcrm-source-details" title="{}">{}</small>'
                "</div>",
                tone,
                obj.get_source_display(),
                obj.source_details,
                obj.source_details,
            )
        return _html(
            '<span class="tcrm-pill {}">{}</span>',
            tone,
            obj.get_source_display(),
        )

    @admin.display(description="Тренировки")
    def sessions_summary_col(self, obj: TrainingCRMClient) -> str:
        """Счётчик проведённых и общих занятий клиента."""
        total = int(getattr(obj, "sessions_total_cnt", 0) or 0)
        done = int(getattr(obj, "sessions_completed_cnt", 0) or 0)
        if total == 0:
            return "—"
        sess_url = (
            reverse("admin:training_trainingcrmsession_changelist")
            + f"?client__id__exact={obj.pk}"
        )
        return _html(
            '<a href="{}" class="tcrm-pill tcrm-pill--green" style="text-decoration:none;">'
            "Проведено: {} / {}</a>",
            sess_url,
            done,
            total,
        )

    def get_changeform_initial_data(
        self, request: HttpRequest
    ) -> dict[str, str | list[str]]:
        """Предзаполнить карточку клиента при переходе из заявки с сайта."""
        initial: dict[str, str | list[str]] = super().get_changeform_initial_data(
            request
        )
        raw_enr_id = request.GET.get("from_enrollment", "")
        if raw_enr_id.isdigit():
            enr = (
                TrainingEnrollment.objects.select_related(
                    "training__coach",
                    "assigned_coach",
                    "requested_coach",
                    "player__user",
                    "desired_court",
                )
                .filter(pk=int(raw_enr_id))
                .first()
            )
            if enr is not None:
                coach = enr.assigned_coach or enr.requested_coach or enr.training.coach
                initial.setdefault("full_name", enr.get_display_name())
                if enr.player_id:
                    initial.setdefault("player", str(enr.player_id))
                if coach is not None:
                    initial.setdefault("assigned_coach", str(coach.pk))
                if enr.whatsapp:
                    initial.setdefault("phone", enr.whatsapp)
                    initial.setdefault("whatsapp", enr.whatsapp)
                if enr.telegram:
                    initial.setdefault("telegram", enr.telegram)
                if enr.email:
                    initial.setdefault("email", enr.email)
                if enr.desired_court_id:
                    initial.setdefault("preferred_court", str(enr.desired_court_id))
                if enr.training.city:
                    initial.setdefault("city", enr.training.city)
                initial.setdefault("source", str(TrainingCRMClientSource.SITE))
                initial.setdefault("source_details", enr.training.title[:200])
                if enr.message:
                    initial.setdefault("notes", enr.message)
        return initial

    def save_model(
        self,
        request: HttpRequest,
        obj: TrainingCRMClient,
        form: Any,
        change: bool,
    ) -> None:
        """Записать автора карточки и привязать исходную заявку, если она передана."""
        if not change and obj.created_by_id is None and request.user.is_authenticated:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)
        if obj.effective_phone and not obj.phone_is_valid:
            messages.warning(
                request,
                f"Телефон «{obj.effective_phone}» сохранён как есть: номер не "
                "распознан, поэтому кнопка звонка в списке не появится. "
                "Проверьте количество цифр — 10 без кода страны или 11 с 7/8.",
            )
        raw_enr_id = request.GET.get("from_enrollment", "")
        if raw_enr_id.isdigit():
            TrainingEnrollment.objects.filter(
                pk=int(raw_enr_id), crm_client__isnull=True
            ).update(crm_client=obj, updated_at=timezone.now())

    def changelist_view(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        """Добавить сводные счётчики над таблицей клиентов."""
        today = timezone.localdate()
        summary = {
            "total": TrainingCRMClient.objects.count(),
            "active": TrainingCRMClient.objects.filter(
                status__in=[
                    TrainingCRMClientStatus.ACTIVE,
                    TrainingCRMClientStatus.TRIAL,
                ]
            ).count(),
            "leads": TrainingCRMClient.objects.filter(
                status=TrainingCRMClientStatus.LEAD
            ).count(),
            "due_today": TrainingCRMClient.objects.filter(
                next_contact_date__isnull=False,
                next_contact_date__lte=today,
            )
            .exclude(status=TrainingCRMClientStatus.INACTIVE)
            .count(),
            "unlinked_enrollments": TrainingEnrollment.objects.filter(
                crm_client__isnull=True
            ).count(),
        }
        ctx = {
            "title": "Единая база клиентов тренировок",
            "crm_clients_summary": summary,
            **(extra_context or {}),
        }
        return super().changelist_view(request, extra_context=ctx)

    def change_view(
        self,
        request: HttpRequest,
        object_id: str,
        form_url: str = "",
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        """Сформировать расширенную карточку клиента с быстрой записью тренировок и звонков."""
        client_obj = (
            TrainingCRMClient.objects.select_related(
                "player__user", "assigned_coach", "preferred_court"
            )
            .filter(pk=object_id)
            .first()
        )
        ctx = dict(extra_context or {})
        if client_obj is not None:
            now = timezone.now()
            today = timezone.localdate()
            sessions = list(
                client_obj.sessions.select_related(
                    "coach", "court", "training"
                ).order_by("-scheduled_at")[:25]
            )
            agg = client_obj.sessions.aggregate(
                completed=Count(
                    "id", filter=Q(status=TrainingCRMSessionStatus.COMPLETED)
                ),
                upcoming=Count(
                    "id",
                    filter=Q(
                        status__in=[
                            TrainingCRMSessionStatus.SCHEDULED,
                            TrainingCRMSessionStatus.CONFIRMED,
                        ],
                        scheduled_at__gte=now,
                    ),
                ),
                paid_sum=Coalesce(
                    Sum(
                        "price",
                        filter=Q(payment_status=TrainingCRMPaymentStatus.PAID),
                    ),
                    Value(Decimal("0.00")),
                    output_field=DecimalField(max_digits=12, decimal_places=2),
                ),
                unpaid_sum=Coalesce(
                    Sum(
                        "price",
                        filter=Q(
                            payment_status=TrainingCRMPaymentStatus.UNPAID,
                            status__in=[
                                TrainingCRMSessionStatus.SCHEDULED,
                                TrainingCRMSessionStatus.CONFIRMED,
                                TrainingCRMSessionStatus.COMPLETED,
                            ],
                        ),
                    ),
                    Value(Decimal("0.00")),
                    output_field=DecimalField(max_digits=12, decimal_places=2),
                ),
            )
            next_session = (
                client_obj.sessions.filter(
                    scheduled_at__gte=now,
                    status__in=[
                        TrainingCRMSessionStatus.SCHEDULED,
                        TrainingCRMSessionStatus.CONFIRMED,
                    ],
                )
                .select_related("court")
                .order_by("scheduled_at")
                .first()
            )
            enrollments = list(
                client_obj.enrollments.select_related(
                    "training", "assigned_coach"
                ).order_by("-created_at")[:15]
            )
            logs = list(
                client_obj.contact_logs.select_related("actor").order_by(
                    "-created_at", "-pk"
                )[:30]
            )

            default_dt = timezone.localtime(now + timedelta(days=1)).replace(
                hour=19, minute=0, second=0, microsecond=0
            )
            default_loc = ""
            if client_obj.preferred_court_id and client_obj.preferred_court:
                default_loc = str(client_obj.preferred_court.name)
            elif client_obj.preferred_location_note:
                default_loc = client_obj.preferred_location_note

            player_admin_url = ""
            player_tournament_crm_url = ""
            if client_obj.player_id:
                player_admin_url = reverse(
                    "admin:users_player_change", args=[client_obj.player_id]
                )
                try:
                    player_tournament_crm_url = reverse(
                        "admin:users_playercrm_change", args=[client_obj.player_id]
                    )
                except Exception:
                    player_tournament_crm_url = ""

            ctx["client_crm"] = {
                "obj": client_obj,
                "skill_display": client_obj.effective_skill_display,
                "kpis": {
                    "completed_sessions": agg["completed"] or 0,
                    "upcoming_sessions": agg["upcoming"] or 0,
                    "paid_sum": agg["paid_sum"] or Decimal("0.00"),
                    "unpaid_sum": agg["unpaid_sum"] or Decimal("0.00"),
                },
                "next_session": next_session,
                "contact_overdue": bool(
                    client_obj.next_contact_date
                    and client_obj.next_contact_date <= today
                    and client_obj.status != TrainingCRMClientStatus.INACTIVE
                ),
                "sessions": sessions,
                "enrollments": enrollments,
                "logs": logs,
                "coaches": list(Coach.objects.filter(is_active=True).order_by("name")),
                "training_types": TrainingType.choices,
                "payment_statuses": TrainingCRMPaymentStatus.choices,
                "session_statuses": TrainingCRMSessionStatus.choices,
                "client_statuses": TrainingCRMClientStatus.choices,
                "default_session_dt": default_dt.strftime("%Y-%m-%dT%H:%M"),
                "default_location": default_loc,
                "player_admin_url": player_admin_url,
                "player_tournament_crm_url": player_tournament_crm_url,
            }
        return super().change_view(request, object_id, form_url, extra_context=ctx)

    def get_urls(self) -> list[URLPattern]:
        """Маршруты автоподстановки игрока, импорта заявок и быстрых форм карточки."""
        urls: list[URLPattern] = super().get_urls()
        custom = [
            path(
                "player-defaults/<int:player_id>/",
                self.admin_site.admin_view(self.player_defaults_view),
                name="training_trainingcrmclient_player_defaults",
            ),
            path(
                "sync-enrollments/",
                self.admin_site.admin_view(self.sync_enrollments_view),
                name="training_trainingcrmclient_sync_enrollments",
            ),
            path(
                "<int:client_id>/quick-session/",
                self.admin_site.admin_view(self.quick_session_view),
                name="training_trainingcrmclient_quick_session",
            ),
            path(
                "<int:client_id>/quick-contact/",
                self.admin_site.admin_view(self.quick_contact_view),
                name="training_trainingcrmclient_quick_contact",
            ),
        ]
        return custom + urls

    def player_defaults_view(
        self, request: HttpRequest, player_id: int
    ) -> JsonResponse:
        """Вернуть контакты и город зарегистрированного игрока для формы клиента CRM."""
        if not self.has_view_permission(request) and not self.has_change_permission(
            request
        ):
            raise PermissionDenied
        player = get_object_or_404(
            Player.objects.select_related("user"),
            pk=player_id,
        )
        return JsonResponse(player_defaults_for_crm_client(player))

    @method_decorator(require_POST)
    def sync_enrollments_view(self, request: HttpRequest) -> HttpResponse:
        """Синхронизировать все не привязанные заявки с сайта в базу клиентов CRM."""
        if not self.has_change_permission(request):
            raise PermissionDenied
        actor = request.user if isinstance(request.user, User) else None
        synced = sync_all_unlinked_enrollments(actor=actor)
        messages.success(
            request,
            f"Импортировано и связано заявок с сайта в базу клиентов CRM: {synced}.",
        )
        return redirect("admin:training_trainingcrmclient_changelist")

    @method_decorator(require_POST)
    def quick_session_view(self, request: HttpRequest, client_id: int) -> HttpResponse:
        """Обработать быструю форму добавления тренировки из карточки клиента."""
        client_obj = get_object_or_404(TrainingCRMClient, pk=client_id)
        if not self.has_change_permission(request, client_obj):
            raise PermissionDenied

        raw_dt = (request.POST.get("scheduled_at") or "").strip()
        parsed_dt: datetime | None = parse_datetime(raw_dt) if raw_dt else None
        if parsed_dt is None:
            messages.error(request, "Укажите корректную дату и время тренировки.")
            return redirect("admin:training_trainingcrmclient_change", client_obj.pk)
        if timezone.is_naive(parsed_dt):
            parsed_dt = timezone.make_aware(parsed_dt, timezone.get_current_timezone())

        raw_coach_id = (request.POST.get("coach_id") or "").strip()
        coach = (
            Coach.objects.filter(pk=int(raw_coach_id)).first()
            if raw_coach_id.isdigit()
            else None
        )

        try:
            price = Decimal((request.POST.get("price") or "0").strip() or "0")
            if price < 0:
                price = Decimal("0.00")
        except InvalidOperation:
            price = Decimal("0.00")

        raw_duration = (request.POST.get("duration_minutes") or "60").strip()
        duration = int(raw_duration) if raw_duration.isdigit() else 60

        training_type = request.POST.get("training_type") or TrainingType.INDIVIDUAL
        if training_type not in {c[0] for c in TrainingType.choices}:
            training_type = TrainingType.INDIVIDUAL

        payment_status = (
            request.POST.get("payment_status") or TrainingCRMPaymentStatus.UNPAID
        )
        if payment_status not in {c[0] for c in TrainingCRMPaymentStatus.choices}:
            payment_status = TrainingCRMPaymentStatus.UNPAID

        sess_status = request.POST.get("status") or TrainingCRMSessionStatus.SCHEDULED
        if sess_status not in {c[0] for c in TrainingCRMSessionStatus.choices}:
            sess_status = TrainingCRMSessionStatus.SCHEDULED

        actor = request.user if isinstance(request.user, User) else None
        session = create_quick_crm_session(
            client_obj,
            actor=actor,
            scheduled_at=parsed_dt,
            duration_minutes=duration,
            training_type=training_type,
            coach=coach,
            location_text=request.POST.get("location_text") or "",
            price=price,
            payment_status=payment_status,
            status=sess_status,
            notes=request.POST.get("notes") or "",
        )
        self.log_change(request, client_obj, f"Добавлено занятие #{session.pk}.")
        messages.success(
            request, "Тренировка добавлена в расписание и карточку клиента."
        )
        return redirect("admin:training_trainingcrmclient_change", client_obj.pk)

    @method_decorator(require_POST)
    def quick_contact_view(self, request: HttpRequest, client_id: int) -> HttpResponse:
        """Сохранить звонок, сообщение или заметку в хронологию клиента."""
        client_obj = get_object_or_404(TrainingCRMClient, pk=client_id)
        if not self.has_change_permission(request, client_obj):
            raise PermissionDenied

        action_type = (
            request.POST.get("action_type") or TrainingCRMContactActionType.NOTE
        )
        if action_type not in {c[0] for c in TrainingCRMContactActionType.choices}:
            action_type = TrainingCRMContactActionType.NOTE

        raw_next = (request.POST.get("next_contact_date") or "").strip()
        next_date = parse_date(raw_next) if raw_next else None
        clear_next = raw_next == "" and client_obj.next_contact_date is not None

        actor = request.user if isinstance(request.user, User) else None
        log_crm_client_contact(
            client_obj,
            actor=actor,
            action_type=action_type,
            note=request.POST.get("note") or "",
            status_after=request.POST.get("status_after") or "",
            next_contact_date=next_date,
            clear_next_contact=clear_next,
        )
        self.log_change(
            request, client_obj, "Добавлена запись в историю контактов CRM."
        )
        messages.success(request, "Контакт сохранён в хронологии клиента.")
        return redirect("admin:training_trainingcrmclient_change", client_obj.pk)


# ---------------------------------------------------------------------------
# Журнал занятий (расписание, посещаемость, оплаты)
# ---------------------------------------------------------------------------


@admin.action(description="Отметить: Проведена и Оплачена")
def mark_sessions_completed_and_paid(
    modeladmin: admin.ModelAdmin[Any],
    request: HttpRequest,
    queryset: QuerySet[TrainingCRMSession],
) -> None:
    """Одним действием закрыть выбранные занятия как проведённые и оплаченные."""
    updated = queryset.update(
        status=TrainingCRMSessionStatus.COMPLETED,
        payment_status=TrainingCRMPaymentStatus.PAID,
        updated_at=timezone.now(),
    )
    messages.success(
        request, f"Отмечено проведёнными и оплаченными занятий: {updated}."
    )


@admin.action(description="Отметить: Оплачено")
def mark_sessions_paid(
    modeladmin: admin.ModelAdmin[Any],
    request: HttpRequest,
    queryset: QuerySet[TrainingCRMSession],
) -> None:
    """Отметить оплату выбранных тренировок."""
    updated = queryset.update(
        payment_status=TrainingCRMPaymentStatus.PAID,
        updated_at=timezone.now(),
    )
    messages.success(request, f"Оплата отмечена для занятий: {updated}.")


@admin.action(description="Отметить: Проведена")
def mark_sessions_completed(
    modeladmin: admin.ModelAdmin[Any],
    request: HttpRequest,
    queryset: QuerySet[TrainingCRMSession],
) -> None:
    """Отметить выбранные занятия проведёнными."""
    updated = queryset.update(
        status=TrainingCRMSessionStatus.COMPLETED,
        updated_at=timezone.now(),
    )
    messages.success(request, f"Отмечено проведёнными занятий: {updated}.")


@admin.register(TrainingCRMSession)
class TrainingCRMSessionAdmin(admin.ModelAdmin):
    """Журнал всех тренировок с клиентами (с сайта и сторонних площадок)."""

    change_list_template = "admin/training/trainingcrmsession/change_list.html"
    change_form_template = "admin/training/base_change_form.html"

    list_display = (
        "session_time_col",
        "client_link_col",
        "coach",
        "format_location_col",
        "price",
        "payment_status",
        "status",
    )
    list_display_links = None
    list_editable = ("payment_status", "status")
    list_filter = (
        "status",
        "payment_status",
        "training_type",
        "sport",
        "coach",
    )
    list_select_related = ("client__player__user", "coach", "court", "training")
    search_fields = (
        "client__full_name",
        "client__phone",
        "client__telegram",
        "location_text",
        "notes",
        "coach__name",
    )
    date_hierarchy = "scheduled_at"
    raw_id_fields = ("client", "training", "enrollment", "court")
    readonly_fields = ("created_by", "created_at", "updated_at")
    actions = [
        mark_sessions_completed_and_paid,
        mark_sessions_paid,
        mark_sessions_completed,
    ]

    fieldsets = (
        (
            "Клиент и тренер",
            {"fields": ("client", "coach", "sport", "training_type")},
        ),
        (
            "Время и место проведения",
            {
                "fields": (
                    "scheduled_at",
                    "duration_minutes",
                    "court",
                    "location_text",
                )
            },
        ),
        (
            "Статус и финансы",
            {
                "fields": (
                    "status",
                    "price",
                    "court_price",
                    "payment_status",
                )
            },
        ),
        (
            "Заметки и привязка к сайту",
            {
                "fields": (
                    "notes",
                    "training",
                    "enrollment",
                    "created_by",
                    "created_at",
                    "updated_at",
                )
            },
        ),
    )

    def get_search_results(
        self,
        request: HttpRequest,
        queryset: QuerySet[TrainingCRMSession],
        search_term: str,
    ) -> tuple[QuerySet[TrainingCRMSession], bool]:
        """Поиск занятий по ФИО/контактам клиента на кириллице, площадке и заметкам."""
        cleaned = (search_term or "").strip()
        if not cleaned:
            return queryset, False
        q = (
            build_client_search_query(cleaned, prefix="client__")
            | Q(location_text__icontains=cleaned)
            | Q(notes__icontains=cleaned)
            | Q(coach__name__icontains=cleaned)
        )
        return queryset.filter(q), False

    @admin.display(description="Дата и время", ordering="scheduled_at")
    def session_time_col(self, obj: TrainingCRMSession) -> str:
        """Дата, время и длительность занятия."""
        url = reverse("admin:training_trainingcrmsession_change", args=[obj.pk])
        local_dt = (
            timezone.localtime(obj.scheduled_at)
            if timezone.is_aware(obj.scheduled_at)
            else obj.scheduled_at
        )
        return _html(
            '<div class="tcrm-cell-stack">'
            '<a href="{}" style="font-weight:700;font-variant-numeric:tabular-nums;">{}</a>'
            '<small style="color:var(--body-quiet-color,#656d76);">{} мин</small>'
            "</div>",
            url,
            local_dt.strftime("%d.%m.%Y %H:%M"),
            obj.duration_minutes,
        )

    @admin.display(description="Клиент", ordering="client__full_name")
    def client_link_col(self, obj: TrainingCRMSession) -> str:
        """Ссылка на карточку клиента CRM и кнопка быстрого звонка."""
        client_url = reverse(
            "admin:training_trainingcrmclient_change", args=[obj.client_id]
        )
        if obj.client.phone_url:
            return _html(
                '<div class="tcrm-cell-stack">'
                '<a href="{}" style="font-weight:600;">{}</a>'
                '<a href="{}" class="tcrm-btn tcrm-btn--sm tcrm-btn--call">{}</a>'
                "</div>",
                client_url,
                obj.client.full_name,
                obj.client.phone_url,
                obj.client.effective_phone,
            )
        return _html(
            '<a href="{}" style="font-weight:600;">{}</a>',
            client_url,
            obj.client.full_name,
        )

    @admin.display(description="Формат / площадка")
    def format_location_col(self, obj: TrainingCRMSession) -> str:
        """Формат занятия и выбранный корт."""
        return _html(
            '<div class="tcrm-cell-stack">'
            "<span>{}</span>"
            '<small style="color:var(--body-quiet-color,#656d76);">{}</small>'
            "</div>",
            obj.get_training_type_display(),
            obj.location_display,
        )

    def save_model(
        self,
        request: HttpRequest,
        obj: TrainingCRMSession,
        form: Any,
        change: bool,
    ) -> None:
        """Записать сотрудника, создавшего занятие."""
        if not change and obj.created_by_id is None and request.user.is_authenticated:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    def changelist_view(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        """Добавить финансовую и количественную сводку по журналу занятий."""
        now = timezone.now()
        agg = TrainingCRMSession.objects.aggregate(
            total=Count("id"),
            upcoming=Count(
                "id",
                filter=Q(
                    scheduled_at__gte=now,
                    status__in=[
                        TrainingCRMSessionStatus.SCHEDULED,
                        TrainingCRMSessionStatus.CONFIRMED,
                    ],
                ),
            ),
            completed=Count("id", filter=Q(status=TrainingCRMSessionStatus.COMPLETED)),
            paid_sum=Coalesce(
                Sum("price", filter=Q(payment_status=TrainingCRMPaymentStatus.PAID)),
                Value(Decimal("0.00")),
                output_field=DecimalField(max_digits=12, decimal_places=2),
            ),
            unpaid_sum=Coalesce(
                Sum(
                    "price",
                    filter=Q(
                        payment_status=TrainingCRMPaymentStatus.UNPAID,
                        status=TrainingCRMSessionStatus.COMPLETED,
                    ),
                ),
                Value(Decimal("0.00")),
                output_field=DecimalField(max_digits=12, decimal_places=2),
            ),
        )
        ctx = {
            "title": "Журнал занятий и расписание",
            "crm_sessions_summary": {
                "total": agg["total"] or 0,
                "upcoming": agg["upcoming"] or 0,
                "completed": agg["completed"] or 0,
                "paid_sum": agg["paid_sum"] or Decimal("0.00"),
                "unpaid_sum": agg["unpaid_sum"] or Decimal("0.00"),
            },
            **(extra_context or {}),
        }
        return super().changelist_view(request, extra_context=ctx)


# ---------------------------------------------------------------------------
# Тренеры, заявки на тренеров и программы тренировок на сайте
# ---------------------------------------------------------------------------


@admin.register(Coach)
class CoachAdmin(admin.ModelAdmin):
    """Управление тренерами сайта, их клиентами и тарифным доступом."""

    form = CoachAdminForm
    change_list_template = "admin/training/base_changelist.html"
    change_form_template = "admin/training/coach/change_form.html"

    class Media:
        js = ("js/city_autocomplete.js", "js/admin_coach_user_defaults.js")

    list_display = (
        "name",
        "user",
        "city",
        "sport",
        "experience_years",
        "crm_load_col",
        "tariff_status_col",
        "is_active",
    )
    list_filter = ("sport", "city", "is_active")
    search_fields = ("name", "bio", "specialization", "city", "phone", "telegram")
    list_editable = ("is_active",)
    prepopulated_fields = {"slug": ("name",)}

    def get_queryset(self, request: HttpRequest) -> QuerySet[Coach]:
        """Предзагрузить количество программ и клиентов тренера."""
        return (
            super()
            .get_queryset(request)
            .select_related("user")
            .annotate(
                trainings_cnt=Count("trainings", distinct=True),
                crm_clients_cnt=Count("crm_clients", distinct=True),
            )
        )

    @admin.display(description="Клиенты / программы")
    def crm_load_col(self, obj: Coach) -> str:
        """Быстрые ссылки на клиентов и программы тренера."""
        clients_cnt = int(getattr(obj, "crm_clients_cnt", 0) or 0)
        trainings_cnt = int(getattr(obj, "trainings_cnt", 0) or 0)
        cl_url = (
            reverse("admin:training_trainingcrmclient_changelist")
            + f"?assigned_coach__id__exact={obj.pk}"
        )
        tr_url = (
            reverse("admin:training_training_changelist")
            + f"?coach__id__exact={obj.pk}"
        )
        return _html(
            '<div class="tcrm-chip-row">'
            '<a href="{}" class="tcrm-pill tcrm-pill--neutral" style="text-decoration:none;">Кл.: {}</a>'
            '<a href="{}" class="tcrm-pill tcrm-pill--blue" style="text-decoration:none;">Прогр.: {}</a>'
            "</div>",
            cl_url,
            clients_cnt,
            tr_url,
            trainings_cnt,
        )

    @admin.display(description="Тариф / подписка")
    def tariff_status_col(self, obj: Coach) -> str:
        """Текущий тарифный статус тренера с учётом глобального переключателя."""
        settings = CoachBillingSettings.load()
        sub = get_active_coach_subscription(obj)
        if not settings.tariffs_enabled:
            if sub is not None:
                label = sub.plan.name if sub.plan else "Льгота назначена"
                return _html(
                    '<span class="tcrm-pill tcrm-pill--green">Бесплатно ({})</span>',
                    label,
                )
            return _html(
                '<span class="tcrm-pill tcrm-pill--green">{}</span>',
                "Бесплатный режим",
            )
        if sub is not None:
            label = (
                "Льгота"
                if sub.is_free_grant and not sub.plan
                else (sub.plan.name if sub.plan else "Активна")
            )
            return _html(
                '<span class="tcrm-pill tcrm-pill--blue">{}</span>',
                label,
            )
        return _html(
            '<span class="tcrm-pill tcrm-pill--amber">{}</span>',
            "Без тарифа",
        )

    def change_view(
        self,
        request: HttpRequest,
        object_id: str,
        form_url: str = "",
        extra_context: dict[str, Any] | None = None,
    ) -> HttpResponse:
        """Передать сводку CRM и подписки в шапку карточки тренера."""
        coach_obj = Coach.objects.select_related("user").filter(pk=object_id).first()
        ctx = dict(extra_context or {})
        if coach_obj is not None:
            norm_phone = normalize_russian_phone(coach_obj.phone)
            ctx["coach_crm"] = {
                "obj": coach_obj,
                "phone_url": f"tel:{norm_phone}" if norm_phone else None,
                "access": get_coach_access_status(coach_obj),
                "clients_count": coach_obj.crm_clients.count(),
                "sessions_count": coach_obj.crm_sessions.count(),
            }
        return super().change_view(request, object_id, form_url, extra_context=ctx)

    def get_urls(self) -> list[URLPattern]:
        """Маршрут автоподстановки данных профиля при выборе пользователя."""
        urls: list[URLPattern] = super().get_urls()
        custom_urls = [
            path(
                "user-defaults/<int:user_id>/",
                self.admin_site.admin_view(self.user_defaults_view),
                name="training_coach_user_defaults",
            ),
        ]
        return custom_urls + urls

    def user_defaults_view(self, request: HttpRequest, user_id: int) -> JsonResponse:
        """Вернуть известные поля профиля для автозаполнения формы тренера."""
        user = get_object_or_404(
            User.objects.select_related("player"),
            pk=user_id,
        )
        return JsonResponse(coach_defaults_from_user(user))


@admin.action(description="Одобрить и добавить тренера на сайт")
def approve_coach_applications(
    modeladmin: admin.ModelAdmin[Any],
    request: HttpRequest,
    queryset: QuerySet[CoachApplication],
) -> None:
    """Массово одобрить заявки «Стать тренером» и создать профили тренеров."""
    pending = queryset.filter(status=CoachApplicationStatus.PENDING)
    ok = err = 0
    for app in pending:
        try:
            app.approve_and_create_coach()
            ok += 1
        except Exception as e:
            logger.exception("Ошибка одобрения заявки тренера %s: %s", app.pk, e)
            err += 1
    if ok:
        messages.success(
            request, f"Одобрено заявок: {ok}. Тренеры добавлены в «Наши тренеры»."
        )
    if err:
        messages.error(request, f"Не удалось одобрить заявок: {err}. См. лог.")


@admin.action(description="Отклонить заявки")
def reject_coach_applications(
    modeladmin: admin.ModelAdmin[Any],
    request: HttpRequest,
    queryset: QuerySet[CoachApplication],
) -> None:
    """Массово отклонить выбранные заявки на статус тренера."""
    pending = list(queryset.filter(status=CoachApplicationStatus.PENDING))
    updated = 0
    for app in pending:
        app.status = CoachApplicationStatus.REJECTED
        app.save(update_fields=["status", "updated_at"])
        updated += 1
        try:
            from apps.core.email_service import send_coach_application_decision_email

            send_coach_application_decision_email(app, approved=False)
        except Exception:
            logger.exception(
                "send_coach_application_decision_email failed | application=%s",
                app.pk,
            )
    if updated:
        messages.success(request, f"Отклонено заявок: {updated}.")


@admin.register(CoachApplication)
class CoachApplicationAdmin(admin.ModelAdmin):
    """Заявки «Стать тренером». После одобрения создаётся Coach."""

    form = CoachApplicationAdminForm
    change_list_template = "admin/training/base_changelist.html"
    change_form_template = "admin/training/coachapplication/change_form.html"

    class Media:
        js = ("js/city_autocomplete.js",)

    list_display = (
        "name",
        "city",
        "sport",
        "applicant_user",
        "applicant_name",
        "applicant_email",
        "status_badge",
        "coach_link",
        "created_at",
    )
    list_filter = ("status", "sport", "city")
    search_fields = (
        "name",
        "city",
        "applicant_name",
        "applicant_email",
        "specialization",
    )
    list_display_links = ("name",)
    actions = [approve_coach_applications, reject_coach_applications]
    readonly_fields = ("status", "coach", "created_at", "updated_at")

    fieldsets = (
        (
            "Заявитель",
            {"fields": ("applicant_name", "applicant_email", "applicant_phone")},
        ),
        (
            None,
            {
                "fields": (
                    "name",
                    "photo",
                    "bio",
                    "experience_years",
                    "specialization",
                    "city",
                    "sports",
                )
            },
        ),
        ("Контакты", {"fields": ("phone", "telegram", "whatsapp", "max_contact")}),
        ("Статус", {"fields": ("status", "coach", "created_at", "updated_at")}),
    )

    @admin.display(description="Статус")
    def status_badge(self, obj: CoachApplication) -> str:
        """Цветной бейдж статуса рассмотрения заявки тренера."""
        colors = {
            CoachApplicationStatus.PENDING: "#f0ad4e",
            CoachApplicationStatus.APPROVED: "#5cb85c",
            CoachApplicationStatus.REJECTED: "#d9534f",
        }
        c = colors.get(obj.status, "#999")
        return _html(
            '<span style="background: {}; color: #fff; padding: 2px 8px; border-radius: 4px;">{}</span>',
            c,
            obj.get_status_display(),
        )

    @admin.display(description="Тренер на сайте")
    def coach_link(self, obj: CoachApplication) -> str:
        """Ссылка на созданный профиль тренера после одобрения."""
        if not obj.coach_id or obj.coach is None:
            return "—"
        return _html(
            '<a href="{}">{}</a>',
            reverse("admin:training_coach_change", args=[obj.coach_id]),
            obj.coach.name,
        )

    def get_urls(self) -> list[URLPattern]:
        """Маршрут принятия решения в 1 клик прямо из карточки заявки."""
        urls: list[URLPattern] = super().get_urls()
        return [
            path(
                "<int:application_id>/decide/",
                self.admin_site.admin_view(self.decide_view),
                name="training_coachapplication_decide",
            ),
        ] + urls

    @method_decorator(require_POST)
    def decide_view(self, request: HttpRequest, application_id: int) -> HttpResponse:
        """Одобрить или отклонить заявку на тренера одним нажатием из формы."""
        app = get_object_or_404(CoachApplication, pk=application_id)
        if not self.has_change_permission(request, app):
            raise PermissionDenied
        if app.status != CoachApplicationStatus.PENDING:
            messages.info(request, "Заявка уже была рассмотрена ранее.")
            return redirect("admin:training_coachapplication_change", app.pk)

        decision = request.POST.get("decision", "")
        if decision == "approve":
            coach = app.approve_and_create_coach()
            self.log_change(
                request, app, f"Заявка одобрена, создан тренер #{coach.pk}."
            )
            messages.success(
                request,
                f"Заявка одобрена! Тренер «{coach.name}» добавлен на сайт.",
            )
            return redirect("admin:training_coach_change", coach.pk)
        if decision == "reject":
            app.status = CoachApplicationStatus.REJECTED
            app.save(update_fields=["status", "updated_at"])
            try:
                from apps.core.email_service import (
                    send_coach_application_decision_email,
                )

                send_coach_application_decision_email(app, approved=False)
            except Exception:
                logger.exception(
                    "send_coach_application_decision_email failed | application=%s",
                    app.pk,
                )
            self.log_change(request, app, "Заявка отклонена.")
            messages.success(request, "Заявка отклонена.")
        return redirect("admin:training_coachapplication_change", app.pk)


@admin.register(Training)
class TrainingAdmin(admin.ModelAdmin):
    """Управление программами тренировок в каталоге сайта."""

    change_list_template = "admin/training/base_changelist.html"
    change_form_template = "admin/training/base_change_form.html"

    class Media:
        js = ("js/city_autocomplete.js",)

    form = AdminTrainingForm
    list_display = (
        "title",
        "sport",
        "types_display",
        "levels_display",
        "coach",
        "courts_display",
        "city",
        "price_range_display",
        "court_price_range_display",
        "is_active",
    )
    list_filter = ("sport", "city", "is_active")
    search_fields = ("title", "description", "coach__name", "city")
    list_editable = ("is_active",)
    prepopulated_fields = {"slug": ("title",)}
    raw_id_fields = ("coach",)
    filter_horizontal = ("courts",)

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "title",
                    "slug",
                    "sports",
                    "short_description",
                    "description",
                    "image",
                )
            },
        ),
        (
            "Типы тренировки и цены",
            {"fields": ("type_prices",)},
        ),
        (
            "Уровни",
            {"fields": ("skill_levels", "target_levels")},
        ),
        ("Тренер и место", {"fields": ("coach", "courts", "city")}),
        ("Параметры", {"fields": ("duration_minutes", "max_participants", "schedule")}),
        (
            "Стоимость корта",
            {"fields": ("court_has_extra_fee", "court_price_min", "court_price_max")},
        ),
        ("Настройки", {"fields": ("is_active",)}),
    )

    @admin.display(description="Типы")
    def types_display(self, obj: Training) -> str:
        """Список типов тренировки через запятую."""
        return ", ".join(obj.training_types_display) or "—"

    @admin.display(description="Уровни")
    def levels_display(self, obj: Training) -> str:
        """Список уровней игры через запятую."""
        return ", ".join(obj.skill_levels_display) or "—"

    @admin.display(description="Корты")
    def courts_display(self, obj: Training) -> str:
        """Краткий список кортов программы."""
        names = list(obj.courts.values_list("name", flat=True)[:6])
        if not names:
            return "—"
        return ", ".join(names[:5]) + (" …" if len(names) > 5 else "")

    @admin.display(description="Цена")
    def price_range_display(self, obj: Training) -> str:
        """Диапазон цен тренировки."""
        return obj.price_display or "—"

    @admin.display(description="Корт")
    def court_price_range_display(self, obj: Training) -> str:
        """Диапазон цен аренды корта."""
        return obj.court_price_display or "—"


# ---------------------------------------------------------------------------
# Заявки на тренировки с сайта и их распределение по тренерам
# ---------------------------------------------------------------------------


@admin.action(description="Внести выбранные в базу CRM")
def sync_selected_enrollments_to_crm(
    modeladmin: admin.ModelAdmin[Any],
    request: HttpRequest,
    queryset: QuerySet[TrainingEnrollment],
) -> None:
    """Создать или обновить карточки клиентов в единой базе CRM из выбранных заявок."""
    actor = request.user if isinstance(request.user, User) else None
    count = 0
    for enrollment in queryset.select_related(
        "training__coach",
        "assigned_coach",
        "requested_coach",
        "player__user",
        "desired_court",
    ):
        sync_enrollment_to_crm_client(enrollment, actor=actor)
        count += 1
    messages.success(request, f"Синхронизировано заявок с базой клиентов CRM: {count}.")


@admin.register(TrainingEnrollment)
class TrainingEnrollmentAdmin(admin.ModelAdmin):
    """Все записи на тренировки и их распределение администраторами платформы."""

    change_list_template = "admin/training/trainingenrollment/change_list.html"
    change_form_template = "admin/training/trainingenrollment/change_form.html"

    class Media:
        css = {"all": ("admin/css/training_enrollment.css",)}

    list_display = (
        "applicant_summary",
        "training_summary",
        "coach_summary",
        "status",
        "distribution_actions",
    )
    list_display_links = None
    list_filter = (
        "assigned_at",
        "assigned_coach",
        "requested_coach",
        "status",
        "training",
    )
    list_select_related = (
        "training",
        "player__user",
        "desired_court",
        "assigned_coach",
        "crm_client",
    )
    search_fields = (
        "full_name",
        "email",
        "telegram",
        "whatsapp",
        "requested_coach_name",
        "player__user__first_name",
        "player__user__last_name",
    )
    list_editable = ("status",)
    raw_id_fields = ("training", "player", "crm_client")
    date_hierarchy = "created_at"
    actions = [sync_selected_enrollments_to_crm]
    readonly_fields = (
        "requested_coach",
        "requested_coach_name",
        "assigned_coach",
        "assigned_by",
        "assigned_at",
        "contacted_at",
        "distribution_actions",
        "created_at",
        "updated_at",
    )

    def changelist_view(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        """Дать списку короткий заголовок, не меняя поиск, фильтры и формы Django."""
        return super().changelist_view(
            request, {"title": "Заявки на тренировки", **(extra_context or {})}
        )

    @admin.display(description="Заявка / контакт", ordering="created_at")
    def applicant_summary(self, obj: TrainingEnrollment) -> str:
        """Объединить имя, контакт, номер и дату заявки без дублирования профиля."""
        return str(
            render_to_string(
                "admin/training/trainingenrollment/applicant_summary.html",
                {"enrollment": obj},
            )
        )

    @admin.display(description="Тренировка", ordering="training__title")
    def training_summary(self, obj: TrainingEnrollment) -> str:
        """Показать тренировку и место в одной компактной ячейке."""
        return str(
            render_to_string(
                "admin/training/trainingenrollment/training_summary.html",
                {"enrollment": obj},
            )
        )

    @admin.display(description="Тренер / распределение", ordering="assigned_at")
    def coach_summary(self, obj: TrainingEnrollment) -> str:
        """Различить исходного тренера и получателя без отдельных колонок."""
        return str(
            render_to_string(
                "admin/training/trainingenrollment/coach_summary.html",
                {"enrollment": obj},
            )
        )

    def formfield_for_choice_field(
        self, db_field: models.Field[Any, Any], request: HttpRequest, **kwargs: Any
    ) -> Any:
        """Подписать выпадающий статус для чтения без заголовка таблицы на телефоне."""
        field = super().formfield_for_choice_field(db_field, request, **kwargs)
        if db_field.name == "status" and field is not None:
            field.widget.attrs["aria-label"] = "Статус заявки"
        return field

    def has_module_permission(self, request: HttpRequest) -> bool:
        """Скрыть раздел от сотрудников без полномочий распределения."""
        return is_enrollment_admin(request.user)

    def has_view_permission(
        self, request: HttpRequest, obj: TrainingEnrollment | None = None
    ) -> bool:
        """Разрешить чтение всех заявок только администраторам распределения."""
        return is_enrollment_admin(request.user)

    def has_change_permission(
        self, request: HttpRequest, obj: TrainingEnrollment | None = None
    ) -> bool:
        """Проверить права изменения заявок и выполнения кнопок распределения."""
        return is_enrollment_admin(request.user)

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Проверить права ручного создания заявки."""
        return is_enrollment_admin(request.user) and super().has_add_permission(request)

    def has_delete_permission(
        self, request: HttpRequest, obj: TrainingEnrollment | None = None
    ) -> bool:
        """Не разрешать удаление чужих записей обычному тренеру-сотруднику."""
        return is_enrollment_admin(request.user) and super().has_delete_permission(
            request, obj
        )

    def get_queryset(self, request: HttpRequest) -> QuerySet[TrainingEnrollment]:
        """Загрузить все записи без дополнительных запросов к назначениям."""
        return (
            super()
            .get_queryset(request)
            .select_related(
                "training",
                "assigned_coach",
                "assigned_by",
                "player__user",
                "desired_court",
                "crm_client",
            )
        )

    @admin.display(description="Распределение")
    def distribution_state(self, obj: TrainingEnrollment) -> str:
        """Показать независимый от обработки заявки статус назначения."""
        return "Распределена" if obj.assigned_at else "Ожидает распределения"

    @admin.display(description="Распределить заявку")
    def distribution_actions(self, obj: TrainingEnrollment) -> str:
        """Кнопки отправляют POST через отдельные формы вне формы списка Django."""
        if not obj.pk or obj.assigned_at:
            return "—"
        return str(
            render_to_string(
                "admin/training/trainingenrollment/distribution_actions.html",
                {"enrollment": obj},
            )
        )

    def get_urls(self) -> list[URLPattern]:
        """Добавить защищённый маршрут распределения конкретной заявки."""
        urls: list[URLPattern] = super().get_urls()
        return [
            path(
                "<int:enrollment_id>/distribute/",
                self.admin_site.admin_view(self.distribute_view),
                name="training_trainingenrollment_distribute",
            )
        ] + urls

    @method_decorator(require_http_methods(["GET", "POST"]))
    def distribute_view(self, request: HttpRequest, enrollment_id: int) -> HttpResponse:
        """Показать активных тренеров или однократно передать заявку выбранному тренеру."""
        if not is_enrollment_admin(request.user):
            raise PermissionDenied
        enrollment = get_object_or_404(self.get_queryset(request), pk=enrollment_id)
        if request.method == "POST":
            raw_id = request.POST.get("coach_id", "")
            try:
                coach_id = int(raw_id) if raw_id else None
            except ValueError:
                messages.error(request, "Выберите активного тренера.")
                return redirect(
                    "admin:training_trainingenrollment_distribute", enrollment_id
                )
            try:
                assigned = distribute_enrollment(
                    enrollment_id,
                    actor=request.user,
                    action=request.POST.get("action", ""),
                    coach_id=coach_id,
                )
            except ValueError as exc:
                messages.error(request, str(exc))
            else:
                self.log_change(
                    request,
                    assigned,
                    f"Заявка назначена тренеру {assigned.assigned_coach}.",
                )
                messages.success(
                    request, f"Заявка передана тренеру {assigned.assigned_coach}."
                )
            return redirect("admin:training_trainingenrollment_changelist")
        context: dict[str, Any] = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": f"Отдать другому тренеру: заявка №{enrollment.pk}",
            "enrollment": enrollment,
            "coaches": available_coaches().exclude(pk=enrollment.requested_coach_id),
        }
        return TemplateResponse(
            request, "admin/training/trainingenrollment/distribute.html", context
        )


# ---------------------------------------------------------------------------
# Тарифы, подписки и настройки монетизации тренеров
# ---------------------------------------------------------------------------


@admin.register(CoachBillingSettings)
class CoachBillingSettingsAdmin(admin.ModelAdmin):
    """Глобальный переключатель бесплатного режима / платных тарифов тренеров."""

    change_form_template = "admin/training/coachbillingsettings/change_form.html"
    list_display = (
        "__str__",
        "tariffs_enabled",
        "coach_cabinet_requires_tariff",
        "training_publish_requires_tariff",
        "free_active_trainings_limit",
    )
    readonly_fields = ("updated_at",)

    fieldsets = (
        (
            "Главный переключатель монетизации",
            {
                "fields": ("tariffs_enabled",),
                "description": (
                    "По умолчанию выключено: все кабинеты тренеров и публикация их "
                    "тренировок бесплатны. Включите, когда будете готовы запустить "
                    "платные тарифы."
                ),
            },
        ),
        (
            "Правила доступа при включённых тарифах",
            {
                "fields": (
                    "coach_cabinet_requires_tariff",
                    "training_publish_requires_tariff",
                    "free_active_trainings_limit",
                    "trial_days_for_new_coaches",
                )
            },
        ),
        (
            "Информирование тренеров в личном кабинете",
            {
                "fields": (
                    "billing_notice_text",
                    "contact_url_for_tariff",
                    "updated_at",
                )
            },
        ),
    )

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Разрешить создание только если единственная запись ещё не создана."""
        return not CoachBillingSettings.objects.exists()

    def has_delete_permission(
        self, request: HttpRequest, obj: CoachBillingSettings | None = None
    ) -> bool:
        """Запретить удаление глобальных настроек тарифов."""
        return False

    def changelist_view(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        """Сразу перенаправлять на форму редактирования единственной записи настроек."""
        obj = CoachBillingSettings.load()
        return redirect(
            reverse("admin:training_coachbillingsettings_change", args=[obj.pk])
        )


@admin.register(CoachTariffPlan)
class CoachTariffPlanAdmin(admin.ModelAdmin):
    """Линейка тарифов и цен для тренеров."""

    change_list_template = "admin/training/base_changelist.html"
    change_form_template = "admin/training/base_change_form.html"

    list_display = (
        "name",
        "price_monthly",
        "duration_days",
        "price_per_training",
        "limit_col",
        "allows_profile_publication",
        "includes_priority_listing",
        "is_active",
        "sort_order",
    )
    list_editable = (
        "price_monthly",
        "is_active",
        "sort_order",
    )
    list_filter = (
        "is_active",
        "allows_profile_publication",
        "includes_priority_listing",
    )
    search_fields = ("name", "slug", "description")
    prepopulated_fields = {"slug": ("name",)}

    fieldsets = (
        (
            "Основное",
            {"fields": ("name", "slug", "description", "sort_order", "is_active")},
        ),
        (
            "Стоимость и период",
            {"fields": ("price_monthly", "duration_days", "price_per_training")},
        ),
        (
            "Квоты и возможности тренера",
            {
                "fields": (
                    "max_active_trainings",
                    "allows_profile_publication",
                    "includes_crm_access",
                    "includes_priority_listing",
                    "is_default_free",
                )
            },
        ),
    )

    @admin.display(description="Лимит тренировок", ordering="max_active_trainings")
    def limit_col(self, obj: CoachTariffPlan) -> str:
        """Человекочитаемый лимит публикаций по тарифу."""
        tone = (
            "tcrm-pill--green" if obj.max_active_trainings == 0 else "tcrm-pill--blue"
        )
        return _html(
            '<span class="tcrm-pill {}">{}</span>',
            tone,
            obj.limit_display,
        )


@admin.action(description="Продлить подписку на 30 дней и активировать")
def extend_coach_subscriptions_30_days(
    modeladmin: admin.ModelAdmin[Any],
    request: HttpRequest,
    queryset: QuerySet[CoachSubscription],
) -> None:
    """Продлить срок выбранных подписок на 30 дней от текущей даты или expires_at."""
    now = timezone.now()
    updated = 0
    for sub in queryset:
        base = sub.expires_at if (sub.expires_at and sub.expires_at > now) else now
        sub.expires_at = base + timedelta(days=30)
        sub.status = CoachSubscriptionStatus.ACTIVE
        sub.save(update_fields=["expires_at", "status", "updated_at"])
        updated += 1
    messages.success(request, f"Продлено на 30 дней подписок: {updated}.")


@admin.action(description="Выдать бессрочную бесплатную льготу")
def grant_free_unlimited_access(
    modeladmin: admin.ModelAdmin[Any],
    request: HttpRequest,
    queryset: QuerySet[CoachSubscription],
) -> None:
    """Назначить выбранным подпискам полный бесплатный льготный доступ."""
    updated = queryset.update(
        is_free_grant=True,
        status=CoachSubscriptionStatus.ACTIVE,
        expires_at=None,
        updated_at=timezone.now(),
    )
    messages.success(request, f"Назначена бессрочная льгота для подписок: {updated}.")


@admin.action(description="Приостановить выбранные подписки")
def pause_coach_subscriptions(
    modeladmin: admin.ModelAdmin[Any],
    request: HttpRequest,
    queryset: QuerySet[CoachSubscription],
) -> None:
    """Перевести выбранные подписки в статус «Приостановлена»."""
    updated = queryset.update(
        status=CoachSubscriptionStatus.PAUSED,
        updated_at=timezone.now(),
    )
    messages.success(request, f"Приостановлено подписок: {updated}.")


@admin.register(CoachSubscription)
class CoachSubscriptionAdmin(admin.ModelAdmin):
    """Индивидуальные подписки и бесплатные льготы тренеров."""

    change_list_template = "admin/training/base_changelist.html"
    change_form_template = "admin/training/base_change_form.html"

    list_display = (
        "coach",
        "plan",
        "validity_badge_col",
        "quota_col",
        "price_paid",
        "started_at",
        "expires_at",
        "is_free_grant",
        "status",
    )
    list_editable = ("status", "is_free_grant")
    list_filter = ("status", "is_free_grant", "plan", "auto_renew")
    list_select_related = ("coach", "plan", "created_by")
    search_fields = ("coach__name", "coach__city", "admin_note")
    raw_id_fields = ("coach",)
    readonly_fields = ("created_by", "created_at", "updated_at")
    actions = [
        extend_coach_subscriptions_30_days,
        grant_free_unlimited_access,
        pause_coach_subscriptions,
    ]

    fieldsets = (
        (
            "Тренер и тариф",
            {
                "fields": (
                    "coach",
                    "plan",
                    "status",
                    "is_free_grant",
                    "max_active_trainings_override",
                )
            },
        ),
        (
            "Срок действия и оплата",
            {
                "fields": (
                    "price_paid",
                    "started_at",
                    "expires_at",
                    "auto_renew",
                )
            },
        ),
        (
            "Примечание",
            {"fields": ("admin_note", "created_by", "created_at", "updated_at")},
        ),
    )

    @admin.display(description="Действует")
    def validity_badge_col(self, obj: CoachSubscription) -> str:
        """Показать реальную активность подписки с учётом дат."""
        if obj.is_currently_valid():
            label = "Льгота активна" if obj.is_free_grant else "Действует"
            return _html('<span class="tcrm-pill tcrm-pill--green">{}</span>', label)
        return _html(
            '<span class="tcrm-pill tcrm-pill--amber">{}</span>',
            "Не действует",
        )

    @admin.display(description="Квота тренировок")
    def quota_col(self, obj: CoachSubscription) -> str:
        """Итоговый лимит активных тренировок для этой подписки."""
        limit = obj.effective_max_active_trainings()
        text = "Безлимит" if limit == 0 else f"До {limit} активн."
        return _html('<span class="tcrm-pill tcrm-pill--neutral">{}</span>', text)

    def save_model(
        self,
        request: HttpRequest,
        obj: CoachSubscription,
        form: Any,
        change: bool,
    ) -> None:
        """Записать администратора, назначившего подписку."""
        if not change and obj.created_by_id is None and request.user.is_authenticated:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)
