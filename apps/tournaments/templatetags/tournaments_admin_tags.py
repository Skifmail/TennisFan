"""Шаблонные теги навигации, сводки и упорядочивания раздела «Турниры» в админке."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django import template
from django.db.models import Count, Q
from django.http import HttpRequest
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from apps.tournaments.models import (
    Match,
    MatchResultProposal,
    SeasonArchive,
    SeasonPoints,
    Tournament,
    TournamentEntryRefundRequest,
    TournamentOnsitePayment,
    TournamentPostpaymentInvoice,
    TournamentStatus,
)

register = template.Library()

_TOURNAMENTS_SIDEBAR_ORDER: dict[str, tuple[int, str]] = {
    "Tournament": (10, "Все турниры"),
    "Match": (20, "Матчи и результаты"),
    "MatchResultProposal": (30, "Подтверждение счёта"),
    "TournamentPlayerResult": (40, "Итоги и места"),
    "TournamentPostpaymentInvoice": (50, "Постоплата (счета)"),
    "TournamentOnsitePayment": (60, "Оплата на корте"),
    "TournamentEntryRefundRequest": (70, "Возвраты взносов"),
    "SeasonPoints": (80, "Очки текущего сезона"),
    "SeasonArchive": (90, "Зал славы (итоги сезонов)"),
}

# Служебные/дублирующие модели остаются зарегистрированными для URL и прав,
# но не загромождают боковое меню раздела «Турниры».
_TOURNAMENTS_HIDDEN_SIDEBAR_MODELS: frozenset[str] = frozenset(
    {
        "TVDTournament",
        "TVDGroup",
        "TVDGroupMember",
        "TournamentRegistrationCoverage",
        "SeasonRating",
        "HeadToHead",
    }
)


def _safe_reverse(viewname: str, **kwargs: Any) -> str:
    """Безопасно получить URL админки или пустую строку."""
    try:
        return str(reverse(viewname, kwargs=kwargs or None))
    except NoReverseMatch:
        return ""


@register.filter
def order_tournaments_models(
    app_dict: dict[str, Any] | list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Упорядочить и очистить пункты меню «Турниры» в боковой панели админки.

    Скрывает внутренние технические таблицы (группы, участники групп, дублирующий
    прокси TVDTournament, покрытия регистраций) и выстраивает понятную структуру.
    Для остальных приложений возвращает исходный список моделей без изменений.
    """
    if isinstance(app_dict, list):
        return app_dict
    models_list = list(app_dict.get("models") or [])
    if app_dict.get("app_label") != "tournaments":
        return models_list

    visible_models: list[dict[str, Any]] = []
    for item in models_list:
        obj_name = str(item.get("object_name") or "")
        if obj_name in _TOURNAMENTS_HIDDEN_SIDEBAR_MODELS:
            continue
        cloned = dict(item)
        if obj_name in _TOURNAMENTS_SIDEBAR_ORDER:
            _, clean_label = _TOURNAMENTS_SIDEBAR_ORDER[obj_name]
            cloned["name"] = clean_label
        visible_models.append(cloned)

    sorted_models = sorted(
        visible_models,
        key=lambda item: (
            _TOURNAMENTS_SIDEBAR_ORDER.get(
                str(item.get("object_name") or ""), (999, "")
            )[0],
            str(item.get("name") or ""),
        ),
    )
    app_url = str(app_dict.get("app_url") or "")
    if app_url:
        hub_item: dict[str, Any] = {
            "name": "Центр турниров",
            "object_name": "TournamentsHub",
            "admin_url": app_url,
            "is_hub": True,
        }
        return [hub_item, *sorted_models]
    return sorted_models


def build_tournaments_dashboard_context() -> dict[str, Any]:
    """Собрать операционные показатели и списки внимания для хаба «Турниры»."""
    now = timezone.now()
    platform_qs = Tournament.objects.filter(club__isnull=True)

    upcoming_qs = platform_qs.filter(status=TournamentStatus.UPCOMING)
    active_qs = platform_qs.filter(status=TournamentStatus.ACTIVE)
    completed_count = platform_qs.filter(status=TournamentStatus.COMPLETED).count()
    cancelled_count = platform_qs.filter(status=TournamentStatus.CANCELLED).count()

    active_postpayment_tournaments = list(
        platform_qs.filter(
            postpayment_window_started_at__isnull=False,
            bracket_generated=False,
        )
        .exclude(status__in=(TournamentStatus.CANCELLED, TournamentStatus.COMPLETED))
        .annotate(
            pending_invoices_count=Count(
                "postpayment_invoices",
                filter=Q(
                    postpayment_invoices__status=TournamentPostpaymentInvoice.Status.PENDING
                ),
            ),
            paid_invoices_count=Count(
                "postpayment_invoices",
                filter=Q(
                    postpayment_invoices__status=TournamentPostpaymentInvoice.Status.PAID
                ),
            ),
        )
        .order_by("postpayment_window_started_at")[:8]
    )

    pending_invoices_total = (
        TournamentPostpaymentInvoice.objects.filter(
            tournament__club__isnull=True,
            tournament__postpayment_window_started_at__isnull=False,
            tournament__bracket_generated=False,
            status=TournamentPostpaymentInvoice.Status.PENDING,
        )
        .exclude(
            tournament__status__in=(
                TournamentStatus.CANCELLED,
                TournamentStatus.COMPLETED,
            )
        )
        .count()
    )

    # Турниры, требующие внимания: прошёл дедлайн без сетки, недобор или скоро постоплата
    attention_candidates = list(
        upcoming_qs.filter(bracket_generated=False)
        .prefetch_related("participants", "teams")
        .order_by("registration_deadline", "start_date")[:24]
    )
    underfill_list: list[dict[str, Any]] = []
    upcoming_open_list: list[dict[str, Any]] = []
    for t in attention_candidates:
        cur = t.get_current_fill_count()
        min_req = t.get_min_fill_required()
        max_lim = t.get_max_fill_limit()
        deadline_passed = bool(
            t.registration_deadline is not None and t.registration_deadline <= now
        )
        is_underfilled = bool(min_req and cur < min_req)
        planned_open = t.get_planned_postpayment_open_at()
        soon_postpayment = bool(
            planned_open is not None
            and t.postpayment_window_started_at is None
            and now < planned_open <= now + timedelta(hours=6)
        )
        item = {
            "tournament": t,
            "current_fill": cur,
            "min_required": min_req,
            "max_limit": max_lim,
            "unit": "пар" if t.is_doubles() else "участн.",
            "deadline_passed": deadline_passed,
            "is_underfilled": is_underfilled,
            "planned_open": planned_open,
            "soon_postpayment": soon_postpayment,
            "auto_cancel_at": (
                t.insufficient_participants_notified_at + timedelta(hours=3)
                if t.insufficient_participants_notified_at
                else None
            ),
        }
        if (
            (deadline_passed and is_underfilled)
            or t.insufficient_participants_notified_at
            or soon_postpayment
        ):
            underfill_list.append(item)
        else:
            upcoming_open_list.append(item)

    pending_proposals_count = MatchResultProposal.objects.filter(
        status=Match.ProposalStatus.PENDING
    ).count()
    expected_onsite_count = TournamentOnsitePayment.objects.filter(
        status=TournamentOnsitePayment.Status.EXPECTED
    ).count()
    refund_requests_count = TournamentEntryRefundRequest.objects.count()

    recent_active_list = list(
        active_qs.select_related("court").order_by("-start_date", "-id")[:6]
    )

    season_leaders = list(
        SeasonPoints.objects.select_related("player__user")
        .filter(current_season_points__gt=0)
        .order_by("-current_season_points")[:5]
    )
    archived_seasons_summary = list(
        SeasonArchive.objects.values("season_year", "season_name", "sport")
        .annotate(players_count=Count("id"))
        .order_by("-season_year", "-season_name")[:4]
    )

    return {
        "kpis": {
            "upcoming_count": upcoming_qs.count(),
            "active_count": active_qs.count(),
            "completed_count": completed_count,
            "cancelled_count": cancelled_count,
            "active_postpayment_windows": len(active_postpayment_tournaments),
            "pending_invoices_total": pending_invoices_total,
            "pending_proposals_count": pending_proposals_count,
            "expected_onsite_count": expected_onsite_count,
            "refund_requests_count": refund_requests_count,
            "attention_count": len(underfill_list),
        },
        "active_postpayment_tournaments": active_postpayment_tournaments,
        "underfill_list": underfill_list[:8],
        "upcoming_open_list": upcoming_open_list[:8],
        "recent_active_list": recent_active_list,
        "season_leaders": season_leaders,
        "archived_seasons_summary": archived_seasons_summary,
    }


@register.simple_tag
def get_tournaments_dashboard() -> dict[str, Any]:
    """Вернуть контекст операционного центра управления турнирами."""
    return build_tournaments_dashboard_context()


@register.inclusion_tag("admin/tournaments/_workspace_nav.html", takes_context=True)
def tournaments_workspace_nav(
    context: dict[str, Any], active_tab: str = ""
) -> dict[str, Any]:
    """Сформировать верхнюю панель навигации раздела «Турниры»."""
    request: HttpRequest | None = context.get("request")
    path = request.path if request is not None else ""
    user = getattr(request, "user", None)

    def _can(model_lower: str) -> bool:
        if not user:
            return False
        return bool(
            user.has_perm(f"tournaments.view_{model_lower}")
            or user.has_perm(f"tournaments.change_{model_lower}")
        )

    pending_invoices = (
        TournamentPostpaymentInvoice.objects.filter(
            tournament__club__isnull=True,
            tournament__postpayment_window_started_at__isnull=False,
            tournament__bracket_generated=False,
            status=TournamentPostpaymentInvoice.Status.PENDING,
        )
        .exclude(
            tournament__status__in=(
                TournamentStatus.CANCELLED,
                TournamentStatus.COMPLETED,
            )
        )
        .count()
    )
    pending_proposals = MatchResultProposal.objects.filter(
        status=Match.ProposalStatus.PENDING
    ).count()
    expected_onsite = TournamentOnsitePayment.objects.filter(
        status=TournamentOnsitePayment.Status.EXPECTED
    ).count()

    hub_url = (
        _safe_reverse("admin:app_list", app_label="tournaments")
        or "/admin/tournaments/"
    )

    raw_tabs: list[dict[str, Any]] = [
        {
            "key": "hub",
            "label": "Центр турниров",
            "url": hub_url,
            "badge": 0,
            "badge_tone": "",
            "visible": True,
        },
        {
            "key": "tournaments",
            "label": "Все турниры",
            "url": _safe_reverse("admin:tournaments_tournament_changelist"),
            "match_prefixes": (
                "/admin/tournaments/tournament/",
                "/admin/tournaments/tvdtournament/",
                "/admin/tournaments/tvdgroup/",
                "/admin/tournaments/tvdgroupmember/",
            ),
            "badge": 0,
            "badge_tone": "",
            "visible": _can("tournament"),
        },
        {
            "key": "matches",
            "label": "Матчи",
            "url": _safe_reverse("admin:tournaments_match_changelist"),
            "match_prefixes": ("/admin/tournaments/match/",),
            "badge": 0,
            "badge_tone": "",
            "visible": _can("match"),
        },
        {
            "key": "proposals",
            "label": "Подтверждение счёта",
            "url": _safe_reverse("admin:tournaments_matchresultproposal_changelist"),
            "match_prefixes": ("/admin/tournaments/matchresultproposal/",),
            "badge": pending_proposals,
            "badge_tone": "warn" if pending_proposals else "",
            "visible": _can("matchresultproposal"),
        },
        {
            "key": "postpayment",
            "label": "Постоплата",
            "url": _safe_reverse(
                "admin:tournaments_tournamentpostpaymentinvoice_changelist"
            ),
            "match_prefixes": (
                "/admin/tournaments/tournamentpostpaymentinvoice/",
                "/admin/tournaments/tournamentregistrationcoverage/",
            ),
            "badge": pending_invoices,
            "badge_tone": "danger" if pending_invoices else "",
            "visible": _can("tournamentpostpaymentinvoice"),
        },
        {
            "key": "onsite",
            "label": "Оплата на корте и возвраты",
            "url": _safe_reverse(
                "admin:tournaments_tournamentonsitepayment_changelist"
            ),
            "match_prefixes": (
                "/admin/tournaments/tournamentonsitepayment/",
                "/admin/tournaments/tournamententryrefundrequest/",
            ),
            "badge": expected_onsite,
            "badge_tone": "warn" if expected_onsite else "",
            "visible": _can("tournamentonsitepayment"),
        },
        {
            "key": "results",
            "label": "Итоги и сезонные очки",
            "url": _safe_reverse("admin:tournaments_seasonpoints_changelist"),
            "match_prefixes": (
                "/admin/tournaments/seasonpoints/",
                "/admin/tournaments/tournamentplayerresult/",
                "/admin/tournaments/seasonrating/",
            ),
            "badge": 0,
            "badge_tone": "",
            "visible": _can("seasonpoints"),
        },
        {
            "key": "archive",
            "label": "Зал славы (архив сезонов)",
            "url": _safe_reverse("admin:tournaments_seasonarchive_changelist"),
            "match_prefixes": ("/admin/tournaments/seasonarchive/",),
            "badge": 0,
            "badge_tone": "",
            "visible": _can("seasonarchive"),
        },
    ]

    tabs: list[dict[str, Any]] = []
    for item in raw_tabs:
        if not item["visible"] or not item["url"]:
            continue
        is_current = False
        if active_tab:
            is_current = item["key"] == active_tab
        elif item["key"] == "hub":
            is_current = path.rstrip("/") == item["url"].rstrip("/")
        else:
            prefixes = item.get("match_prefixes") or (item["url"],)
            is_current = any(path.startswith(prefix) for prefix in prefixes)
        item["is_current"] = is_current
        tabs.append(item)

    add_tournament_url = (
        _safe_reverse("admin:tournaments_tournament_add")
        if bool(user and user.has_perm("tournaments.add_tournament"))
        else ""
    )
    refunds_url = (
        _safe_reverse("admin:tournaments_tournamententryrefundrequest_changelist")
        if _can("tournamententryrefundrequest")
        else ""
    )

    return {
        "tabs": tabs,
        "add_tournament_url": add_tournament_url,
        "refunds_url": refunds_url,
        "pending_invoices": pending_invoices,
    }
