"""Шаблонные теги навигации и сводных счётчиков раздела «CRM-тренировки»."""

from __future__ import annotations

from typing import Any

from django import template
from django.http import HttpRequest
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from apps.training.enrollment_services import is_enrollment_admin
from apps.training.models import (
    CoachApplication,
    CoachApplicationStatus,
    CoachBillingSettings,
    TrainingCRMClient,
    TrainingCRMClientStatus,
    TrainingCRMSession,
    TrainingCRMSessionStatus,
    TrainingEnrollment,
)

register = template.Library()

_SIDEBAR_MODEL_ORDER: dict[str, int] = {
    "TrainingCRMClient": 10,
    "TrainingCRMSession": 20,
    "TrainingEnrollment": 30,
    "Coach": 40,
    "CoachApplication": 50,
    "Training": 60,
    "CoachSubscription": 70,
    "CoachTariffPlan": 80,
    "CoachBillingSettings": 90,
}


@register.filter
def order_training_crm_models(
    app_dict: dict[str, Any] | list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Упорядочить пункты меню «CRM-тренировки» в логической последовательности CRM.

    Принимает как словарь приложения Django, так и уже подготовленный список моделей
    (когда фильтр вызывается вторым в цепочке). Для остальных приложений возвращает
    исходный список моделей без изменений.
    """
    if isinstance(app_dict, list):
        models_list = list(app_dict)
        if not any(
            str(item.get("object_name") or "") in _SIDEBAR_MODEL_ORDER
            for item in models_list
        ):
            return models_list
        app_url = _training_hub_url()
    else:
        models_list = list(app_dict.get("models") or [])
        if app_dict.get("app_label") != "training":
            return models_list
        app_url = str(app_dict.get("app_url") or "")

    sorted_models = sorted(
        models_list,
        key=lambda item: (
            _SIDEBAR_MODEL_ORDER.get(str(item.get("object_name") or ""), 999),
            str(item.get("name") or ""),
        ),
    )
    if app_url:
        hub_item: dict[str, Any] = {
            "name": "Сводка CRM",
            "object_name": "TrainingCRMHub",
            "admin_url": app_url,
            "is_hub": True,
        }
        return [hub_item, *sorted_models]
    return sorted_models


def _training_hub_url() -> str:
    """URL сводки «CRM-тренировки» для списка моделей без контекста приложения."""
    try:
        return str(reverse("admin:app_list", kwargs={"app_label": "training"}))
    except NoReverseMatch:
        return "/admin/training/"


def _safe_reverse(viewname: str) -> str:
    """Безопасно получить URL админки или пустую строку."""
    try:
        return str(reverse(viewname))
    except NoReverseMatch:
        return ""


@register.simple_tag
def get_training_crm_dashboard() -> dict[str, Any]:
    """Вернуть полный контекст операционного дашборда «CRM-тренировки»."""
    from apps.training.crm_services import build_training_crm_dashboard_context

    return build_training_crm_dashboard_context()


@register.inclusion_tag("admin/training/_crm_nav.html", takes_context=True)
def training_crm_workspace_nav(
    context: dict[str, Any], active_tab: str = ""
) -> dict[str, Any]:
    """Сформировать верхнюю панель навигации рабочего пространства «CRM-тренировки»."""
    request: HttpRequest | None = context.get("request")
    path = request.path if request is not None else ""
    user = getattr(request, "user", None)

    today = timezone.localdate()
    billing = CoachBillingSettings.load()

    can_enrollments = bool(user and is_enrollment_admin(user))
    pending_enrollments = (
        TrainingEnrollment.objects.filter(assigned_at__isnull=True).count()
        if can_enrollments
        else 0
    )
    pending_coach_apps = CoachApplication.objects.filter(
        status=CoachApplicationStatus.PENDING
    ).count()
    due_contacts = (
        TrainingCRMClient.objects.filter(
            next_contact_date__isnull=False,
            next_contact_date__lte=today,
        )
        .exclude(status=TrainingCRMClientStatus.INACTIVE)
        .count()
    )
    today_sessions = (
        TrainingCRMSession.objects.filter(scheduled_at__date=today)
        .exclude(
            status__in=[
                TrainingCRMSessionStatus.CANCELLED_CLIENT,
                TrainingCRMSessionStatus.CANCELLED_COACH,
            ]
        )
        .count()
    )

    hub_url = _safe_reverse("admin:app_list")
    try:
        hub_url = reverse("admin:app_list", kwargs={"app_label": "training"})
    except NoReverseMatch:
        hub_url = "/admin/training/"

    raw_tabs: list[dict[str, Any]] = [
        {
            "key": "hub",
            "label": "Сводка CRM",
            "url": hub_url,
            "badge": 0,
            "badge_tone": "",
            "visible": True,
        },
        {
            "key": "clients",
            "label": "База клиентов",
            "url": _safe_reverse("admin:training_trainingcrmclient_changelist"),
            "badge": due_contacts,
            "badge_tone": "warn" if due_contacts else "",
            "visible": bool(
                user
                and (
                    user.has_perm("training.view_trainingcrmclient")
                    or user.has_perm("training.change_trainingcrmclient")
                )
            ),
        },
        {
            "key": "sessions",
            "label": "Журнал занятий",
            "url": _safe_reverse("admin:training_trainingcrmsession_changelist"),
            "badge": today_sessions,
            "badge_tone": "info" if today_sessions else "",
            "visible": bool(
                user
                and (
                    user.has_perm("training.view_trainingcrmsession")
                    or user.has_perm("training.change_trainingcrmsession")
                )
            ),
        },
        {
            "key": "enrollments",
            "label": "Заявки с сайта",
            "url": _safe_reverse("admin:training_trainingenrollment_changelist"),
            "badge": pending_enrollments,
            "badge_tone": "danger" if pending_enrollments else "",
            "visible": can_enrollments,
        },
        {
            "key": "coaches",
            "label": "Тренеры",
            "url": _safe_reverse("admin:training_coach_changelist"),
            "badge": 0,
            "badge_tone": "",
            "visible": bool(
                user
                and (
                    user.has_perm("training.view_coach")
                    or user.has_perm("training.change_coach")
                )
            ),
        },
        {
            "key": "applications",
            "label": "Заявки на тренера",
            "url": _safe_reverse("admin:training_coachapplication_changelist"),
            "badge": pending_coach_apps,
            "badge_tone": "warn" if pending_coach_apps else "",
            "visible": bool(
                user
                and (
                    user.has_perm("training.view_coachapplication")
                    or user.has_perm("training.change_coachapplication")
                )
            ),
        },
        {
            "key": "trainings",
            "label": "Тренировки",
            "url": _safe_reverse("admin:training_training_changelist"),
            "badge": 0,
            "badge_tone": "",
            "visible": bool(
                user
                and (
                    user.has_perm("training.view_training")
                    or user.has_perm("training.change_training")
                )
            ),
        },
        {
            "key": "subscriptions",
            "label": "Подписки",
            "url": _safe_reverse("admin:training_coachsubscription_changelist"),
            "badge": 0,
            "badge_tone": "",
            "visible": bool(
                user
                and (
                    user.has_perm("training.view_coachsubscription")
                    or user.has_perm("training.change_coachsubscription")
                )
            ),
        },
        {
            "key": "tariffs",
            "label": "Тарифы",
            "url": _safe_reverse("admin:training_coachtariffplan_changelist"),
            "badge": 0,
            "badge_tone": "",
            "visible": bool(
                user
                and (
                    user.has_perm("training.view_coachtariffplan")
                    or user.has_perm("training.change_coachtariffplan")
                )
            ),
        },
        {
            "key": "billing_settings",
            "label": "Настройки тарифов",
            "url": _safe_reverse("admin:training_coachbillingsettings_changelist"),
            "badge": 0,
            "badge_tone": "",
            "visible": bool(
                user
                and (
                    user.has_perm("training.view_coachbillingsettings")
                    or user.has_perm("training.change_coachbillingsettings")
                )
            ),
        },
    ]

    tabs: list[dict[str, Any]] = []
    for tab in raw_tabs:
        if not tab["visible"] or not tab["url"]:
            continue
        is_current = False
        if active_tab:
            is_current = tab["key"] == active_tab
        elif tab["key"] == "hub":
            is_current = path.rstrip("/") == tab["url"].rstrip("/")
        else:
            is_current = path.startswith(tab["url"])
        tab["is_current"] = is_current
        tabs.append(tab)

    can_add_client = bool(user and user.has_perm("training.add_trainingcrmclient"))
    can_add_session = bool(user and user.has_perm("training.add_trainingcrmsession"))

    return {
        "tabs": tabs,
        "tariffs_enabled": billing.tariffs_enabled,
        "billing_settings_url": _safe_reverse(
            "admin:training_coachbillingsettings_changelist"
        ),
        "add_client_url": (
            _safe_reverse("admin:training_trainingcrmclient_add")
            if can_add_client
            else ""
        ),
        "add_session_url": (
            _safe_reverse("admin:training_trainingcrmsession_add")
            if can_add_session
            else ""
        ),
    }
