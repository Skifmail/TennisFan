"""
Core views - main pages.
"""

import csv
import json
import logging
import re
from calendar import monthrange
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db import models
from django.db.models import Count, IntegerField, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import linebreaks
from django.views.decorators.http import require_http_methods, require_safe
from loguru import logger as map_logger

from apps.clubs.models import (
    Club,
    ClubApplicationStatus,
    ClubJoinRequest,
    ClubJoinRequestStatus,
    ClubMemberStatus,
    ClubStatus,
    ClubSubscription,
    ClubSubscriptionStatus,
)
from apps.content.models import News, RulesSection
from apps.core.image_variants import avatar_urls
from apps.courts.models import Court
from apps.payments.models import PaymentRecord
from apps.subscriptions.models import UserSubscription
from apps.tournaments.landing import build_home_filter_chips
from apps.tournaments.models import (
    Match,
    SeasonArchive,
    Tournament,
    TournamentDuration,
    TournamentGender,
    TournamentStatus,
)
from apps.tournaments.platform_home import (
    CLUB_FILTER_CLUB_ONLY,
    CLUB_FILTER_PLATFORM,
    attach_home_tournament_rows,
    club_filter_choices_for_tournament_lists,
    load_user_club_ids_for_platform_tournaments,
    order_tournaments_active_first,
    order_with_cancelled_last,
)
from apps.training.models import Coach
from apps.users.display import format_user_display_name
from apps.users.models import Player, SkillLevel
from apps.users.rating_utils import rating_to_ntrp_level

from .activity import (
    HOME_ACTIVITY_SEEN_COOKIE,
    annotate_home_activity_new_events,
    format_new_home_activity_label,
    get_public_home_activity_events,
    latest_home_activity_event_id,
    log_activity,
    mark_platform_dashboard_seen,
    parse_home_activity_seen_id,
    set_home_activity_seen_cookie,
)
from .city_map_coordinates import (
    AmbiguousLocalityError,
    LocalityCoordinates,
    load_reference_localities,
    resolve_locality,
)
from .forms import FeedbackForm, PlatformActivityAnnounceForm
from .home_city_counters import (
    SPARRINGS_SEEN_COOKIE,
    TOURNAMENTS_SEEN_COOKIE,
    build_home_city_counters,
    parse_seen_at,
    viewer_city,
    viewer_player_id,
)
from .localities import (
    ST_CITY,
    YANDEX_SUGGEST_MIN_QUERY,
    fetch_yandex_localities,
    upsert_locality,
)
from .models import (
    City,
    EmailDeliveryBanner,
    PlatformActivityEvent,
    SupportMessage,
    SupportThread,
    TechnicalWorksBanner,
)
from .support_antispam import (
    CAPTCHA_ERROR_MESSAGE,
    RATE_LIMIT_ERROR_MESSAGE,
    captcha_enabled,
    consume_support_rate_limit,
    get_client_ip,
    verify_smartcaptcha,
)
from .support_notifications import (
    send_admin_support_notification,
    send_user_support_reply_async,
)
from .support_service import (
    SupportAuthor,
    can_delete_support_message,
    can_edit_support_message,
    create_admin_reply,
    create_user_message,
    delete_support_message,
    get_threads_for_admin,
    get_unread_count_for_admin,
    get_unread_count_for_user,
    mark_thread_read_by_admin,
    mark_thread_read_by_user,
    update_support_message_text,
)
from .text_search import build_contains_all_words_q, filter_field_contains_ci

logger = logging.getLogger(__name__)


def _get_geocoder_api_key() -> str:
    """Вернуть ключ для Yandex Geocoder с корректным fallback."""
    return (
        getattr(settings, "YANDEX_GEOCODER_API_KEY", None)
        or getattr(settings, "YANDEX_MAPS_API_KEY", "")
        or ""
    )


def _get_geocoder_referer() -> str:
    """Вернуть Referer для Yandex Geocoder (если ключ ограничен по домену)."""
    return str(getattr(settings, "YANDEX_GEOCODER_REFERER", "") or "")


def _build_cities_map_payload() -> list[dict[str, Any]]:
    """Собрать данные городов и игроков для карты."""
    players = (
        Player.objects.filter(is_bye=False, is_verified=True)
        .exclude(city__exact="")
        .select_related("user")
        .order_by("city", "-total_points", "id")
    )
    if not players:
        return []

    localities = [
        LocalityCoordinates(
            row.name,
            row.region,
            row.settlement_type,
            (
                (float(row.lat), float(row.lng))
                if row.lat is not None and row.lng is not None
                else None
            ),
        )
        for row in City.objects.all()
    ]
    reference = load_reference_localities(
        Path(settings.BASE_DIR) / "static" / "documents" / "city.csv"
    )
    fallback_coords = {
        "Москва": (55.7558, 37.6173),
        "Санкт-Петербург": (59.9343, 30.3351),
        "Казань": (55.7961, 49.1064),
        "Екатеринбург": (56.8389, 60.6057),
        "Новосибирск": (55.0084, 82.9357),
    }

    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    next_city_id = 1

    for player in players:
        raw_city_name = (player.city or "").strip()
        if not raw_city_name:
            continue
        try:
            locality = resolve_locality(raw_city_name, localities, reference)
        except AmbiguousLocalityError:
            map_logger.warning(
                "Неоднозначный населённый пункт на карте", city=raw_city_name
            )
            continue
        locality_key = locality.identity
        if locality_key not in grouped:
            city_name = locality.label
            coords = locality.coordinates
            if (
                coords is None
                and not locality.region
                and locality.settlement_type == ST_CITY
            ):
                coords = fallback_coords.get(locality.name)
            if coords is None:
                # Пробуем геокодировать и сохраняем в справочник, чтобы не терять города.
                yandex_geocoder_api_key = _get_geocoder_api_key()
                yandex_geocoder_referer = _get_geocoder_referer()
                if yandex_geocoder_api_key:
                    from apps.courts.geocoder import geocode_address

                    geocode_query = city_name
                    if locality.settlement_type == ST_CITY and locality.region:
                        geocode_query = f"{locality.name}, {locality.region}"
                    lat, lng = geocode_address(
                        geocode_query,
                        api_key=yandex_geocoder_api_key,
                        referer=yandex_geocoder_referer or None,
                        hint_city=geocode_query,
                    )
                    if lat is not None and lng is not None:
                        coords = (float(lat), float(lng))
                        city_obj, _ = upsert_locality(
                            name=locality.name,
                            settlement_type=locality.settlement_type,
                            region=locality.region,
                        )
                        if city_obj.lat is None or city_obj.lng is None:
                            city_obj.lat = coords[0]
                            city_obj.lng = coords[1]
                            city_obj.save(update_fields=["lat", "lng"])
            if coords is None:
                continue
            grouped[locality_key] = {
                "id": next_city_id,
                "name": city_name,
                "lat": float(coords[0]),
                "lng": float(coords[1]),
                "players": [],
            }
            next_city_id += 1

        full_name = str(player).strip()
        avatar_thumb, avatar_full = avatar_urls(player.avatar)
        grouped[locality_key]["players"].append(
            {
                "id": player.pk,
                "name": full_name,
                "rating": int(round(float(player.total_points))),
                "avatar_url": avatar_full,
                "avatar_thumb_url": avatar_thumb,
            }
        )

    result: list[dict[str, Any]] = []
    for city in grouped.values():
        city_players = city["players"]
        city["players_count"] = len(city_players)
        city["players"] = sorted(city_players, key=lambda p: p["rating"], reverse=True)
        result.append(city)

    result.sort(key=lambda city: (-city["players_count"], city["name"]))
    return result


def _make_aware_datetime(
    year: int,
    month: int,
    day: int,
    hour: int = 0,
    minute: int = 0,
    second: int = 0,
) -> datetime:
    """Создаёт timezone-aware datetime в текущем часовом поясе."""
    naive_value = datetime(year, month, day, hour, minute, second)
    return cast(
        datetime,
        timezone.make_aware(naive_value, timezone.get_current_timezone()),
    )


def _name_search_variants(text: str) -> set[str]:
    """Сформировать варианты строки для регистронезависимого поиска (SQLite + PG).

    Args:
        text: Исходная строка поиска.

    Returns:
        Набор вариантов написания для фильтра ``__contains``.
    """
    cleaned = text.strip()
    if not cleaned:
        return set()
    variants = {
        cleaned,
        cleaned.lower(),
        cleaned.upper(),
        cleaned.capitalize(),
        cleaned.title(),
    }
    parts = cleaned.split()
    if len(parts) > 1:
        variants.add(" ".join(part.capitalize() for part in parts))
        variants.add(" ".join(part.lower() for part in parts))
        variants.add(" ".join(part.upper() for part in parts))
    return {variant for variant in variants if variant}


def _filter_platform_activity_by_name(
    qs: models.QuerySet, activity_q: str
) -> models.QuerySet:
    """Отфильтровать ленту по имени без учёта регистра (в т.ч. кириллица в SQLite).

    Args:
        qs: Базовый queryset событий ленты.
        activity_q: Строка поиска по имени, email или снимку actor_name.

    Returns:
        QuerySet с применённым фильтром по имени.
    """
    variants = _name_search_variants(activity_q)
    if not variants:
        return qs
    name_filter = Q()
    for variant in variants:
        name_filter |= (
            Q(actor_name__contains=variant)
            | Q(actor__first_name__contains=variant)
            | Q(actor__last_name__contains=variant)
            | Q(actor__email__contains=variant)
        )
    return qs.filter(name_filter)


def _build_platform_activity_queryset(
    request: HttpRequest,
) -> tuple[Any, bool, str, dict[str, str]]:
    """Построить queryset ленты активности по GET-фильтрам дашборда.

    Учитывает поиск по имени (за всё время), фильтр по типу события и диапазону
    дат. Без фильтров возвращает события текущего месяца.

    Args:
        request: HTTP-запрос с GET-параметрами act_q, act_type, act_from, act_to.

    Returns:
        tuple: queryset событий, флаг наличия фильтра, подпись периода и словарь
        применённых значений фильтров.
    """
    activity_q = (request.GET.get("act_q") or "").strip()
    activity_type = (request.GET.get("act_type") or "").strip()
    activity_from_raw = (request.GET.get("act_from") or "").strip()
    activity_to_raw = (request.GET.get("act_to") or "").strip()

    if activity_type not in set(PlatformActivityEvent.EventType.values):
        activity_type = ""

    def _parse(raw: str):
        try:
            return datetime.strptime(raw, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return None

    activity_from = _parse(activity_from_raw)
    activity_to = _parse(activity_to_raw)
    is_filtered = bool(activity_q or activity_type or activity_from or activity_to)

    qs = PlatformActivityEvent.objects.select_related("actor", "actor__player")
    if activity_q:
        qs = _filter_platform_activity_by_name(qs, activity_q)
    if activity_type:
        qs = qs.filter(event_type=activity_type)
    if activity_from:
        qs = qs.filter(created_at__date__gte=activity_from)
    if activity_to:
        qs = qs.filter(created_at__date__lte=activity_to)

    if is_filtered:
        period_label = "по заданному фильтру"
    else:
        today = timezone.localdate()
        month_start = today.replace(day=1)
        qs = qs.filter(
            created_at__gte=_make_aware_datetime(
                month_start.year, month_start.month, month_start.day
            )
        )
        period_label = "за текущий месяц"

    filters = {
        "q": activity_q,
        "type": activity_type,
        "from": activity_from_raw,
        "to": activity_to_raw,
    }
    return qs, is_filtered, period_label, filters


def _russian_plural_form_index(value: int) -> int:
    """Возвращает индекс формы слова для русского склонения по числу.

    Args:
        value: Число, для которого подбирается форма.

    Returns:
        int: Индекс формы (0, 1 или 2).
    """
    numeric_value = abs(value)
    remainder_100 = numeric_value % 100
    remainder_10 = numeric_value % 10
    if 11 <= remainder_100 <= 14:
        return 2
    if remainder_10 == 1:
        return 0
    if 2 <= remainder_10 <= 4:
        return 1
    return 2


def _ru_pluralize(value: int, forms: tuple[str, str, str]) -> str:
    """Возвращает правильную форму слова для русского языка.

    Args:
        value: Число для выбора формы.
        forms: Три формы слова (1, 2–4, 5+).

    Returns:
        str: Одна из трёх форм слова.
    """
    return forms[_russian_plural_form_index(value)]


def _ru_verb_by_count(value: int, singular: str, plural: str) -> str:
    """Возвращает глагол в единственном или множественном числе.

    Args:
        value: Число, определяющее форму глагола.
        singular: Форма для 1, 21, 31 и т.д.
        plural: Форма для остальных чисел.

    Returns:
        str: Подходящая форма глагола.
    """
    return singular if _russian_plural_form_index(value) == 0 else plural


def _format_expiring_player_subscriptions_attention(
    subscriptions: list[UserSubscription],
) -> tuple[str, list[dict[str, str]]]:
    """Формирует описание и список игроков с истекающими подписками.

    Args:
        subscriptions: Активные подписки, заканчивающиеся в ближайшие 7 дней.

    Returns:
        tuple[str, list[dict[str, str]]]: Текст описания и записи для UI.
    """
    entries: list[dict[str, str]] = []
    for subscription in subscriptions:
        entries.append(
            {
                "name": format_user_display_name(subscription.user),
                "meta": timezone.localtime(subscription.end_date).strftime("%d.%m.%Y"),
                "meta_prefix": "до",
                "url": reverse(
                    "admin:subscriptions_usersubscription_change",
                    args=[subscription.pk],
                ),
            }
        )

    count = len(subscriptions)
    if count == 1:
        subscription = subscriptions[0]
        player_name = format_user_display_name(subscription.user)
        end_date = timezone.localtime(subscription.end_date).strftime("%d.%m.%Y")
        return f"Подписка игрока {player_name} закончится {end_date}.", entries

    noun = _ru_pluralize(count, ("подписка", "подписки", "подписок"))
    verb = _ru_verb_by_count(count, "заканчивается", "заканчиваются")
    return f"{count} {noun} {verb} в ближайшие 7 дней.", entries


def _pending_join_requests_admin_url() -> str:
    """URL списка заявок на вступление в админке, отфильтрованный по pending."""
    return (
        f"{reverse('admin:clubs_clubjoinrequest_changelist')}"
        f"?status__exact={ClubJoinRequestStatus.PENDING}"
    )


def _format_pending_join_requests_attention(
    requests: list[ClubJoinRequest],
    total_count: int,
) -> tuple[str, list[dict[str, str]]]:
    """Формирует описание и список заявок на вступление для панели платформы.

    Args:
        requests: Pending-заявки для отображения в блоке внимания.
        total_count: Полное число pending-заявок.

    Returns:
        tuple[str, list[dict[str, str]]]: Текст описания и записи для UI.
    """
    entries: list[dict[str, str]] = []
    for req in requests:
        player_name = format_user_display_name(req.user)
        entries.append(
            {
                "name": f"{player_name} → {req.club.name}",
                "meta": timezone.localtime(req.created_at).strftime("%d.%m.%Y"),
                "meta_prefix": "подана",
                "url": reverse(
                    "admin:clubs_clubjoinrequest_change",
                    args=[req.pk],
                ),
            }
        )
    noun = _ru_pluralize(total_count, ("заявка", "заявки", "заявок"))
    verb = _ru_verb_by_count(total_count, "ожидает", "ожидают")
    return f"{total_count} {noun} {verb} решения.", entries


def _tournament_admin_change_url(tournament) -> str:
    """URL карточки турнира в админке (клубный proxy или глобальный).

    Клубные турниры зарегистрированы как ``clubs.ClubTournament`` и
    исключены из ``tournaments.Tournament`` queryset — ссылка на
    ``tournaments_tournament_change`` для них отдаёт «не существует».

    Args:
        tournament: Экземпляр Tournament (с клубом или без).

    Returns:
        str: Путь change-view в Django admin.
    """
    if getattr(tournament, "club_id", None):
        return str(
            reverse(
                "admin:clubs_clubtournament_change",
                args=[tournament.pk],
            )
        )
    return str(
        reverse(
            "admin:tournaments_tournament_change",
            args=[tournament.pk],
        )
    )


def _format_low_fill_tournaments_attention(
    items: list[dict[str, Any]],
) -> tuple[str, list[dict[str, str]], str, str]:
    """Формирует блок внимания по платформенным турнирам с недобором.

    Args:
        items: Словари с ключами ``object``, ``participants_count``,
            ``min_required`` (только турниры без клуба).

    Returns:
        tuple: Описание, записи для UI, подпись кнопки, URL действия.
    """
    count = len(items)
    if count == 1:
        tournament = items[0]["object"]
        participants_count = items[0]["participants_count"]
        min_required = items[0]["min_required"]
        city_suffix = f" · {tournament.city}" if tournament.city else ""
        description = (
            f"«{tournament.name}»: набрано {participants_count} "
            f"из минимальных {min_required}{city_suffix}."
        )
        action_url = _tournament_admin_change_url(tournament)
        # Один турнир — без дублирующего списка entries.
        return description, [], "Открыть турнир", action_url

    entries: list[dict[str, str]] = []
    for item in items:
        tournament = item["object"]
        min_required = item["min_required"]
        participants_count = item["participants_count"]
        city_suffix = f" · {tournament.city}" if tournament.city else ""
        entries.append(
            {
                "name": tournament.name,
                "meta": f"{participants_count}/{min_required}{city_suffix}",
                "meta_prefix": "набрано",
                "url": _tournament_admin_change_url(tournament),
            }
        )

    noun = _ru_pluralize(count, ("турнир", "турнира", "турниров"))
    verb = _ru_verb_by_count(count, "не набрал", "не набрали")
    description = f"{count} {noun} {verb} минимальный состав."
    action_label = "К турнирам"
    action_url = _tournament_admin_change_url(items[0]["object"])
    return description, entries, action_label, action_url


@login_required
def platform_dashboard(request: HttpRequest) -> HttpResponse:
    """Глобальный дашборд платформы для staff/superuser."""
    if not (request.user.is_staff or request.user.is_superuser):
        messages.error(
            request, "Доступ к панели платформы есть только у администратора."
        )
        return redirect("home")

    mark_platform_dashboard_seen(request.user)

    now = timezone.now()
    today = timezone.localdate()
    current_month_start = today.replace(day=1)
    previous_month_end = current_month_start - timedelta(days=1)
    previous_month_start = previous_month_end.replace(day=1)
    current_month_start_dt = _make_aware_datetime(
        current_month_start.year,
        current_month_start.month,
        current_month_start.day,
    )
    previous_month_start_dt = _make_aware_datetime(
        previous_month_start.year,
        previous_month_start.month,
        previous_month_start.day,
    )
    previous_month_end_dt = _make_aware_datetime(
        previous_month_end.year,
        previous_month_end.month,
        previous_month_end.day,
        23,
        59,
        59,
    )
    next_14_days = today + timedelta(days=14)
    next_7_days = now + timedelta(days=7)
    last_30_days = now - timedelta(days=30)
    previous_30_days_start = now - timedelta(days=60)
    month_names_ru = (
        "Январь",
        "Февраль",
        "Март",
        "Апрель",
        "Май",
        "Июнь",
        "Июль",
        "Август",
        "Сентябрь",
        "Октябрь",
        "Ноябрь",
        "Декабрь",
    )

    clubs_total = Club.objects.count()
    operational_clubs_count = Club.objects.filter(
        status__in=[ClubStatus.ACTIVE, ClubStatus.TRIAL]
    ).count()
    suspended_clubs_count = Club.objects.filter(status=ClubStatus.SUSPENDED).count()
    new_clubs_30d = Club.objects.filter(created_at__gte=last_30_days).count()
    previous_new_clubs_30d = Club.objects.filter(
        created_at__gte=previous_30_days_start,
        created_at__lt=last_30_days,
    ).count()

    players_total = Player.objects.filter(is_bye=False).count()
    active_player_ids = set(
        Match.objects.filter(
            match_type=Match.MatchType.TOURNAMENT,
            created_at__gte=last_30_days,
        )
        .filter(Q(player1__is_bye=False) | Q(player2__is_bye=False))
        .values_list("player1_id", "player2_id", "partner1_id", "partner2_id")
    )
    active_player_ids_flat = {
        player_id for ids in active_player_ids for player_id in ids if player_id
    }
    previous_active_matches = Match.objects.filter(
        match_type=Match.MatchType.TOURNAMENT,
        created_at__gte=previous_30_days_start,
        created_at__lt=last_30_days,
    ).values_list("player1_id", "player2_id", "partner1_id", "partner2_id")
    previous_active_player_ids = {
        player_id for ids in previous_active_matches for player_id in ids if player_id
    }
    active_players_count = len(active_player_ids_flat)
    previous_active_players_count = len(previous_active_player_ids)
    activity_rate = (
        round((active_players_count / players_total) * 100) if players_total else 0
    )

    # KPI и операционный горизонт — только турниры платформы.
    # Клубные турниры живут в панели клуба и не смешиваются сюда.
    platform_tournaments = Tournament.objects.filter(club__isnull=True)
    tournaments_this_month = platform_tournaments.filter(
        start_date__year=today.year,
        start_date__month=today.month,
    ).count()
    tournaments_previous_month = platform_tournaments.filter(
        start_date__gte=previous_month_start,
        start_date__lte=previous_month_end,
    ).count()
    upcoming_tournaments_qs = order_with_cancelled_last(
        platform_tournaments.filter(
            Q(start_date__gte=today)
            | Q(start_date__isnull=True, start_after_fill=True, bracket_generated=False)
        ).exclude(status=TournamentStatus.CANCELLED),
        "start_date",
        "registration_deadline",
    )
    nearest_tournaments_count = upcoming_tournaments_qs.filter(
        start_date__lte=next_14_days
    ).count()

    active_user_subscriptions = UserSubscription.objects.filter(
        is_active=True,
        end_date__gt=now,
    ).count()
    expiring_user_subscriptions = list(
        UserSubscription.objects.filter(
            is_active=True,
            end_date__gt=now,
            end_date__lte=next_7_days,
        )
        .select_related("user", "tier")
        .order_by("end_date")
    )
    expiring_user_subscriptions_count = len(expiring_user_subscriptions)
    expiring_club_subscriptions_count = ClubSubscription.objects.filter(
        status=ClubSubscriptionStatus.ACTIVE,
        ends_at__gt=now,
        ends_at__lte=next_7_days,
    ).count()
    ending_trials_count = Club.objects.filter(
        status=ClubStatus.TRIAL,
        trial_ends_at__gt=now,
        trial_ends_at__lte=next_7_days,
    ).count()

    payments_this_month = PaymentRecord.objects.filter(
        status="succeeded",
        paid_at__gte=current_month_start_dt,
    )
    payments_previous_month = PaymentRecord.objects.filter(
        status="succeeded",
        paid_at__gte=previous_month_start_dt,
        paid_at__lte=previous_month_end_dt,
    )
    subscription_revenue_month = payments_this_month.filter(
        payment_type=PaymentRecord.PaymentType.SUBSCRIPTION
    ).aggregate(total=Coalesce(Sum("amount"), Decimal("0")))["total"] or Decimal("0")
    tournament_revenue_month = payments_this_month.filter(
        payment_type=PaymentRecord.PaymentType.TOURNAMENT
    ).aggregate(total=Coalesce(Sum("amount"), Decimal("0")))["total"] or Decimal("0")
    donation_revenue_month = payments_this_month.filter(
        payment_type=PaymentRecord.PaymentType.DONATION
    ).aggregate(total=Coalesce(Sum("amount"), Decimal("0")))["total"] or Decimal("0")
    club_subscription_revenue_month = ClubSubscription.objects.filter(
        started_at__gte=current_month_start_dt,
        price__gt=0,
    ).aggregate(total=Coalesce(Sum("price"), Decimal("0")))["total"] or Decimal("0")
    total_platform_revenue_month = (
        subscription_revenue_month
        + tournament_revenue_month
        + donation_revenue_month
        + club_subscription_revenue_month
    )
    previous_platform_revenue_month = (
        payments_previous_month.aggregate(total=Coalesce(Sum("amount"), Decimal("0")))[
            "total"
        ]
        or Decimal("0")
    ) + (
        ClubSubscription.objects.filter(
            started_at__gte=previous_month_start_dt,
            started_at__lte=previous_month_end_dt,
            price__gt=0,
        ).aggregate(total=Coalesce(Sum("price"), Decimal("0")))["total"]
        or Decimal("0")
    )
    total_platform_revenue = (
        PaymentRecord.objects.filter(status="succeeded").aggregate(
            total=Coalesce(Sum("amount"), Decimal("0"))
        )["total"]
        or Decimal("0")
    ) + (
        ClubSubscription.objects.filter(price__gt=0).aggregate(
            total=Coalesce(Sum("price"), Decimal("0"))
        )["total"]
        or Decimal("0")
    )

    payment_years = {
        dt.year
        for dt in PaymentRecord.objects.filter(status="succeeded").dates(
            "paid_at", "year"
        )
    }
    club_subscription_years = {
        dt.year
        for dt in ClubSubscription.objects.filter(price__gt=0).dates(
            "started_at", "year"
        )
    }
    available_years = {today.year, *payment_years, *club_subscription_years}
    finance_year_options = sorted(
        {int(year) for year in available_years if year},
        reverse=True,
    )
    selected_year = today.year
    selected_year_raw = request.GET.get("finance_year")
    if selected_year_raw and selected_year_raw.isdigit():
        selected_year_candidate = int(selected_year_raw)
        if selected_year_candidate in finance_year_options:
            selected_year = selected_year_candidate

    selected_month: int | None = None
    selected_month_raw = request.GET.get("finance_month")
    if selected_month_raw and selected_month_raw.isdigit():
        selected_month_candidate = int(selected_month_raw)
        if 1 <= selected_month_candidate <= 12:
            selected_month = selected_month_candidate

    if selected_month:
        finance_period_label = f"{month_names_ru[selected_month - 1]} {selected_year}"
        finance_period_start = _make_aware_datetime(
            selected_year,
            selected_month,
            1,
        )
        finance_period_end = _make_aware_datetime(
            selected_year,
            selected_month,
            monthrange(selected_year, selected_month)[1],
            23,
            59,
            59,
        )
        previous_month = 12 if selected_month == 1 else selected_month - 1
        previous_month_year = (
            selected_year - 1 if selected_month == 1 else selected_year
        )
        previous_period_label = (
            f"{month_names_ru[previous_month - 1]} {previous_month_year}"
        )
        previous_period_start = _make_aware_datetime(
            previous_month_year,
            previous_month,
            1,
        )
        previous_period_end = _make_aware_datetime(
            previous_month_year,
            previous_month,
            monthrange(previous_month_year, previous_month)[1],
            23,
            59,
            59,
        )
    else:
        finance_period_label = f"{selected_year} год"
        finance_period_start = _make_aware_datetime(selected_year, 1, 1)
        finance_period_end = _make_aware_datetime(selected_year, 12, 31, 23, 59, 59)
        previous_period_label = f"{selected_year - 1} год"
        previous_period_start = _make_aware_datetime(selected_year - 1, 1, 1)
        previous_period_end = _make_aware_datetime(
            selected_year - 1, 12, 31, 23, 59, 59
        )

    finance_payments = PaymentRecord.objects.filter(
        status="succeeded",
        paid_at__gte=finance_period_start,
        paid_at__lte=finance_period_end,
    )
    finance_previous_payments = PaymentRecord.objects.filter(
        status="succeeded",
        paid_at__gte=previous_period_start,
        paid_at__lte=previous_period_end,
    )
    finance_club_subscriptions = ClubSubscription.objects.filter(
        started_at__gte=finance_period_start,
        started_at__lte=finance_period_end,
        price__gt=0,
    )
    finance_previous_club_subscriptions = ClubSubscription.objects.filter(
        started_at__gte=previous_period_start,
        started_at__lte=previous_period_end,
        price__gt=0,
    )

    finance_subscription_revenue = finance_payments.filter(
        payment_type=PaymentRecord.PaymentType.SUBSCRIPTION
    ).aggregate(total=Coalesce(Sum("amount"), Decimal("0")))["total"] or Decimal("0")
    finance_tournament_revenue = finance_payments.filter(
        payment_type=PaymentRecord.PaymentType.TOURNAMENT
    ).aggregate(total=Coalesce(Sum("amount"), Decimal("0")))["total"] or Decimal("0")
    finance_donation_revenue = finance_payments.filter(
        payment_type=PaymentRecord.PaymentType.DONATION
    ).aggregate(total=Coalesce(Sum("amount"), Decimal("0")))["total"] or Decimal("0")
    finance_donation_revenue_all_time = PaymentRecord.objects.filter(
        status="succeeded",
        payment_type=PaymentRecord.PaymentType.DONATION,
    ).aggregate(total=Coalesce(Sum("amount"), Decimal("0")))["total"] or Decimal("0")
    finance_club_revenue = finance_club_subscriptions.aggregate(
        total=Coalesce(Sum("price"), Decimal("0"))
    )["total"] or Decimal("0")
    finance_total_revenue = (
        finance_subscription_revenue
        + finance_tournament_revenue
        + finance_donation_revenue
        + finance_club_revenue
    )
    finance_previous_total_revenue = (
        finance_previous_payments.aggregate(
            total=Coalesce(Sum("amount"), Decimal("0"))
        )["total"]
        or Decimal("0")
    ) + (
        finance_previous_club_subscriptions.aggregate(
            total=Coalesce(Sum("price"), Decimal("0"))
        )["total"]
        or Decimal("0")
    )

    pending_join_request_qs = (
        ClubJoinRequest.objects.filter(status=ClubJoinRequestStatus.PENDING)
        .select_related("club", "user")
        .order_by("-created_at")
    )
    pending_join_requests = pending_join_request_qs.count()
    pending_interclub_applications = (
        Club.objects.filter(
            tournament_applications__status=ClubApplicationStatus.PENDING
        )
        .distinct()
        .count()
    )

    low_fill_tournaments: list[dict[str, Any]] = []
    upcoming_tournaments: list[dict[str, Any]] = []
    # Смотрим горизонт 14 дней для недобора; в таблице — первые 5 стартов.
    for tournament in upcoming_tournaments_qs.filter(start_date__lte=next_14_days)[:30]:
        if tournament.is_doubles():
            participants_count = tournament.full_teams_count()
            min_required = tournament.min_teams
            target_participants = tournament.max_teams
        else:
            participants_count = tournament.participants.count()
            min_required = tournament.min_participants
            target_participants = tournament.max_participants
        needs_attention = bool(
            min_required is not None
            and participants_count < min_required
            and not tournament.bracket_generated
            and tournament.status != TournamentStatus.CANCELLED
        )
        if needs_attention:
            low_fill_tournaments.append(
                {
                    "object": tournament,
                    "participants_count": participants_count,
                    "min_required": min_required,
                }
            )

    for tournament in upcoming_tournaments_qs[:5]:
        if tournament.is_doubles():
            participants_count = tournament.full_teams_count()
            min_required = tournament.min_teams
            target_participants = tournament.max_teams
        else:
            participants_count = tournament.participants.count()
            min_required = tournament.min_participants
            target_participants = tournament.max_participants
        needs_attention = bool(
            min_required is not None
            and participants_count < min_required
            and not tournament.bracket_generated
            and tournament.status != TournamentStatus.CANCELLED
        )
        upcoming_tournaments.append(
            {
                "object": tournament,
                "participants_count": participants_count,
                "target_participants": target_participants,
                "needs_attention": needs_attention,
                "admin_url": _tournament_admin_change_url(tournament),
            }
        )

    recent_clubs = list(Club.objects.order_by("-created_at")[:4])
    clubs_expiring = list(
        ClubSubscription.objects.filter(
            status=ClubSubscriptionStatus.ACTIVE,
            ends_at__gt=now,
            ends_at__lte=next_7_days,
        )
        .select_related("club")
        .order_by("ends_at")[:4]
    )
    top_clubs = list(
        Club.objects.annotate(
            active_members_count=Count(
                "members",
                filter=Q(members__status=ClubMemberStatus.ACTIVE),
                distinct=True,
            ),
            tournaments_month_count=Count(
                "tournaments",
                filter=Q(
                    tournaments__start_date__year=today.year,
                    tournaments__start_date__month=today.month,
                ),
                distinct=True,
            ),
        ).order_by("-active_members_count", "-tournaments_month_count", "name")[:4]
    )

    months_ru = (
        "янв",
        "фев",
        "мар",
        "апр",
        "мая",
        "июн",
        "июл",
        "авг",
        "сен",
        "окт",
        "ноя",
        "дек",
    )
    growth_raw: list[dict[str, Any]] = []
    for offset in range(5, -1, -1):
        month_index = current_month_start.month - offset
        month_anchor_year = current_month_start.year + ((month_index - 1) // 12)
        month_anchor_month = ((month_index - 1) % 12) + 1
        month_anchor = current_month_start.replace(
            year=month_anchor_year,
            month=month_anchor_month,
        )
        month_end = (month_anchor.replace(day=28) + timedelta(days=4)).replace(
            day=1
        ) - timedelta(days=1)
        value = Player.objects.filter(
            is_bye=False,
            created_at__date__gte=month_anchor,
            created_at__date__lte=month_end,
        ).count()
        growth_raw.append(
            {
                "label": f"{months_ru[month_anchor.month - 1]} {str(month_anchor.year)[-2:]}",
                "value": value,
            }
        )
    growth_max = max([point["value"] for point in growth_raw] + [1])
    player_growth_points = [
        {**point, "height": max(14, round((point["value"] / growth_max) * 100))}
        for point in growth_raw
    ]

    attention_items: list[dict[str, Any]] = []
    if suspended_clubs_count:
        attention_items.append(
            {
                "tone": "critical",
                "title": "Есть приостановленные клубы",
                "description": f"{suspended_clubs_count} клубов сейчас в suspended-статусе.",
                "action_label": "Клубы в админке",
                "action_url": reverse("admin:clubs_club_changelist"),
            }
        )
    if expiring_club_subscriptions_count:
        attention_items.append(
            {
                "tone": "warning",
                "title": "Истекают подписки клубов",
                "description": f"{expiring_club_subscriptions_count} клубов требуют продления в ближайшие 7 дней.",
                "action_label": "Подписки клубов",
                "action_url": reverse("admin:clubs_clubsubscription_changelist"),
            }
        )
    if ending_trials_count:
        attention_items.append(
            {
                "tone": "warning",
                "title": "Заканчиваются trial-периоды",
                "description": f"{ending_trials_count} клубов скоро перейдут в зону риска.",
                "action_label": "Клубы",
                "action_url": reverse("admin:clubs_club_changelist"),
            }
        )
    if low_fill_tournaments:
        low_fill_description, low_fill_entries, low_fill_label, low_fill_url = (
            _format_low_fill_tournaments_attention(low_fill_tournaments)
        )
        attention_items.append(
            {
                "tone": "warning",
                "title": "Турниры с недобором участников",
                "description": low_fill_description,
                "entries": low_fill_entries,
                "action_label": low_fill_label,
                "action_url": low_fill_url,
            }
        )
    if pending_interclub_applications:
        attention_items.append(
            {
                "tone": "info",
                "title": "Есть межклубные заявки",
                "description": f"{pending_interclub_applications} клубов ждут ответа по межклубным заявкам.",
                "action_label": "Клубы",
                "action_url": reverse(
                    "admin:clubs_clubtournamentapplication_changelist"
                ),
            }
        )
    if pending_join_requests:
        pending_description, pending_entries = _format_pending_join_requests_attention(
            list(pending_join_request_qs[:10]),
            pending_join_requests,
        )
        attention_items.append(
            {
                "tone": "info",
                "title": "Заявки на вступление в клубы",
                "description": pending_description,
                "entries": pending_entries,
                "action_label": "Заявки",
                "action_url": _pending_join_requests_admin_url(),
            }
        )
    if expiring_user_subscriptions_count:
        expiring_description, expiring_entries = (
            _format_expiring_player_subscriptions_attention(expiring_user_subscriptions)
        )
        attention_items.append(
            {
                "tone": "info",
                "title": "Истекают подписки игроков",
                "description": expiring_description,
                "entries": expiring_entries,
                "action_label": "Подписки игроков",
                "action_url": reverse(
                    "admin:subscriptions_usersubscription_changelist"
                ),
            }
        )

    status_summary = (
        attention_items[0]["description"]
        if attention_items
        else f"Платформа работает стабильно: {nearest_tournaments_count} стартов на горизонте 14 дней."
    )

    summary_cards = [
        {
            "label": "Клубы на платформе",
            "value": str(clubs_total),
            "delta": f"{new_clubs_30d - previous_new_clubs_30d:+d} к прошлым 30 дням",
            "meta": f"{operational_clubs_count} работают, {suspended_clubs_count} приостановлены",
            "tone": "default",
        },
        {
            "label": "Игроки платформы",
            "value": str(players_total),
            "delta": f"{active_players_count - previous_active_players_count:+d} активных к прошлым 30 дням",
            "meta": f"{activity_rate}% базы участвовали в матчах",
            "tone": "accent",
        },
        {
            "label": "Турниры в этом месяце",
            "value": str(tournaments_this_month),
            "delta": f"{tournaments_this_month - tournaments_previous_month:+d} к прошлому месяцу",
            "meta": f"{nearest_tournaments_count} стартов в следующие 14 дней",
            "tone": "default",
        },
        {
            "label": "Подписки игроков",
            "value": str(active_user_subscriptions),
            "delta": (
                "1 истекает скоро"
                if expiring_user_subscriptions_count == 1
                else f"{expiring_user_subscriptions_count} истекают скоро"
            ),
            "meta": "Активные пользовательские подписки",
            "tone": "default",
        },
        {
            "label": "Выручка платформы",
            "value": f"{total_platform_revenue_month:.0f} ₽",
            "delta": f"{total_platform_revenue_month - previous_platform_revenue_month:+.0f} ₽ к прошлому месяцу",
            "meta": "Все платежи платформы за текущий месяц",
            "tone": (
                "warning"
                if total_platform_revenue_month < previous_platform_revenue_month
                else "default"
            ),
        },
    ]

    finance_summary = (
        f"За период {finance_period_label} платформа собрала {finance_total_revenue:.0f} ₽. "
        f"Изменение к периоду {previous_period_label}: {finance_total_revenue - finance_previous_total_revenue:+.0f} ₽."
    )
    finance_cards = [
        {
            "label": "Подписки игроков",
            "value": f"{finance_subscription_revenue:.0f} ₽",
            "meta": f"Доход от пользовательских подписок за {finance_period_label.lower()}",
            "tone": "accent",
        },
        {
            "label": "Подписки клубов",
            "value": f"{finance_club_revenue:.0f} ₽",
            "meta": f"Доход от подписок клубов за {finance_period_label.lower()}",
            "tone": "default",
        },
        {
            "label": "Турнирные оплаты",
            "value": f"{finance_tournament_revenue:.0f} ₽",
            "meta": f"Платежи за турниры за {finance_period_label.lower()}",
            "tone": "default",
        },
        {
            "label": "Донаты и всё время",
            "value": f"{finance_donation_revenue_all_time:.0f} ₽",
            "meta": f"Суммарно платформа обработала {total_platform_revenue:.0f} ₽",
            "tone": "default",
        },
    ]

    finance_chart_raw: list[dict[str, Any]] = []
    if selected_month:
        days_in_month = monthrange(selected_year, selected_month)[1]
        for day in range(1, days_in_month + 1):
            point_date = _make_aware_datetime(selected_year, selected_month, day).date()
            payment_total = PaymentRecord.objects.filter(
                status="succeeded",
                paid_at__date=point_date,
            ).aggregate(total=Coalesce(Sum("amount"), Decimal("0")))[
                "total"
            ] or Decimal(
                "0"
            )
            club_total = ClubSubscription.objects.filter(
                started_at__date=point_date,
                price__gt=0,
            ).aggregate(total=Coalesce(Sum("price"), Decimal("0")))["total"] or Decimal(
                "0"
            )
            finance_chart_raw.append(
                {
                    "label": f"{day:02d}",
                    "value": int(payment_total + club_total),
                }
            )
    else:
        for month_number in range(1, 13):
            month_start = _make_aware_datetime(selected_year, month_number, 1)
            month_end = _make_aware_datetime(
                selected_year,
                month_number,
                monthrange(selected_year, month_number)[1],
                23,
                59,
                59,
            )
            payment_total = PaymentRecord.objects.filter(
                status="succeeded",
                paid_at__gte=month_start,
                paid_at__lte=month_end,
            ).aggregate(total=Coalesce(Sum("amount"), Decimal("0")))[
                "total"
            ] or Decimal(
                "0"
            )
            club_total = ClubSubscription.objects.filter(
                started_at__gte=month_start,
                started_at__lte=month_end,
                price__gt=0,
            ).aggregate(total=Coalesce(Sum("price"), Decimal("0")))["total"] or Decimal(
                "0"
            )
            finance_chart_raw.append(
                {
                    "label": month_names_ru[month_number - 1][:3],
                    "value": int(payment_total + club_total),
                }
            )
    finance_chart_max = max([point["value"] for point in finance_chart_raw] + [1])
    finance_chart_points = [
        {**point, "height": max(14, round((point["value"] / finance_chart_max) * 100))}
        for point in finance_chart_raw
    ]

    finance_month_options = [
        {"value": month_number, "label": month_names_ru[month_number - 1]}
        for month_number in range(1, 13)
    ]
    support_unread_count = get_unread_count_for_admin()
    support_recent_threads = get_threads_for_admin(limit=5)

    # ------------------------------------------------------------------
    # Лента активности платформы (вечный журнал действий пользователей)
    # ------------------------------------------------------------------
    (
        activity_qs,
        activity_is_filtered,
        activity_period_label,
        activity_filters,
    ) = _build_platform_activity_queryset(request)
    activity_total_count = activity_qs.count()
    activity_paginator = Paginator(activity_qs, 60)
    activity_page = activity_paginator.get_page(request.GET.get("act_page") or 1)

    activity_query = request.GET.copy()
    activity_query.pop("act_page", None)
    activity_querystring = activity_query.urlencode()

    context = {
        "status_summary": status_summary,
        "summary_cards": summary_cards,
        "finance_summary": finance_summary,
        "finance_cards": finance_cards,
        "finance_chart_points": finance_chart_points,
        "finance_year_options": finance_year_options,
        "finance_month_options": finance_month_options,
        "selected_finance_year": selected_year,
        "selected_finance_month": selected_month,
        "finance_period_label": finance_period_label,
        "attention_items": attention_items,
        "upcoming_tournaments": upcoming_tournaments,
        "player_growth_points": player_growth_points,
        "recent_clubs": recent_clubs,
        "clubs_expiring": clubs_expiring,
        "top_clubs": top_clubs,
        "activity_rate": activity_rate,
        "nearest_tournaments_count": nearest_tournaments_count,
        "active_user_subscriptions": active_user_subscriptions,
        "support_unread_count": support_unread_count,
        "support_recent_threads": support_recent_threads,
        "activity_page": activity_page,
        "activity_total_count": activity_total_count,
        "activity_event_type_options": PlatformActivityEvent.EventType.choices,
        "activity_is_filtered": activity_is_filtered,
        "activity_period_label": activity_period_label,
        "activity_querystring": activity_querystring,
        "activity_filters": activity_filters,
    }
    return render(request, "core/platform_dashboard.html", context)


def _is_platform_admin(user: Any) -> bool:
    """Проверить, что пользователь может управлять лентой платформы.

    Args:
        user: Текущий пользователь запроса.

    Returns:
        bool: True для staff или superuser.
    """
    return bool(
        getattr(user, "is_authenticated", False)
        and (getattr(user, "is_staff", False) or getattr(user, "is_superuser", False))
    )


def _announce_redirect_response(next_page: str) -> HttpResponse:
    """Вернуть редирект после работы с объявлением в ленте.

    Args:
        next_page: ``home`` — к ленте на главной, иначе панель платформы.
            Якорь в URL не используем: Safari на редиректе его отбрасывает.

    Returns:
        HttpResponse: Редирект на разрешённую страницу.
    """
    if next_page == "home":
        return HttpResponseRedirect(f"{reverse('home')}?focus=home-activity")
    return HttpResponseRedirect(f"{reverse('platform_dashboard')}?focus=activity")


def _get_admin_announcement(event_id: int) -> PlatformActivityEvent | None:
    """Найти ручное сообщение админа в ленте.

    Args:
        event_id: Идентификатор события.

    Returns:
        PlatformActivityEvent | None: Объявление либо None, если это не оно.
    """
    try:
        return cast(
            PlatformActivityEvent,
            PlatformActivityEvent.objects.get(
                pk=event_id,
                event_type=PlatformActivityEvent.EventType.ADMIN_ANNOUNCEMENT,
            ),
        )
    except PlatformActivityEvent.DoesNotExist:
        return None


@login_required
@require_http_methods(["POST"])
def platform_activity_announce(request: HttpRequest) -> HttpResponse:
    """Опубликовать официальное сообщение TennisFan в публичную ленту.

    Args:
        request: POST с полем ``message`` от staff-пользователя.
            Опционально ``next=home`` — вернуться к ленте на главной.

    Returns:
        HttpResponse: Редирект на главную или панель платформы.
    """
    if not _is_platform_admin(request.user):
        messages.error(
            request, "Публиковать сообщения в ленту может только администратор."
        )
        return redirect("home")

    form = PlatformActivityAnnounceForm(request.POST)
    redirect_response = _announce_redirect_response(
        (request.POST.get("next") or "").strip()
    )
    if not form.is_valid():
        messages.error(request, "Введите текст сообщения.")
        return redirect_response

    log_activity(
        event_type=PlatformActivityEvent.EventType.ADMIN_ANNOUNCEMENT,
        actor=request.user,
        actor_name="TennisFan",
        actor_role="Админ",
        description=form.cleaned_data["message"],
    )
    messages.success(request, "Сообщение опубликовано в ленте событий.")
    return redirect_response


@login_required
@require_http_methods(["POST"])
def platform_activity_announce_edit(
    request: HttpRequest,
    event_id: int,
) -> HttpResponse:
    """Изменить текст ручного сообщения в публичной ленте.

    Args:
        request: POST с полем ``message``.
        event_id: Идентификатор объявления.

    Returns:
        HttpResponse: Редирект на главную или панель платформы.
    """
    if not _is_platform_admin(request.user):
        messages.error(
            request, "Редактировать сообщения в ленте может только администратор."
        )
        return redirect("home")

    redirect_response = _announce_redirect_response(
        (request.POST.get("next") or "").strip()
    )
    event = _get_admin_announcement(event_id)
    if event is None:
        messages.error(request, "Сообщение не найдено.")
        return redirect_response

    form = PlatformActivityAnnounceForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Введите текст сообщения.")
        return redirect_response

    event.description = form.cleaned_data["message"]
    event.save(update_fields=["description"])
    messages.success(request, "Сообщение обновлено.")
    return redirect_response


@login_required
@require_http_methods(["POST"])
def platform_activity_announce_delete(
    request: HttpRequest,
    event_id: int,
) -> HttpResponse:
    """Удалить ручное сообщение из публичной ленты.

    Args:
        request: POST от staff-пользователя.
        event_id: Идентификатор объявления.

    Returns:
        HttpResponse: Редирект на главную или панель платформы.
    """
    if not _is_platform_admin(request.user):
        messages.error(
            request, "Удалять сообщения из ленты может только администратор."
        )
        return redirect("home")

    redirect_response = _announce_redirect_response(
        (request.POST.get("next") or "").strip()
    )
    event = _get_admin_announcement(event_id)
    if event is None:
        messages.error(request, "Сообщение не найдено.")
        return redirect_response

    event.delete()
    messages.success(request, "Сообщение удалено из ленты.")
    return redirect_response


@login_required
@require_safe
def platform_players_export(request: HttpRequest) -> HttpResponse:
    """Выгружает список игроков платформы в CSV для staff/superuser."""
    if not (request.user.is_staff or request.user.is_superuser):
        messages.error(
            request, "Доступ к панели платформы есть только у администратора."
        )
        return redirect("home")

    players = (
        Player.objects.filter(is_bye=False)
        .select_related("user")
        .order_by("user__email")
    )
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="platform_players.csv"'
    response.write("\ufeff")

    writer = csv.writer(response)
    writer.writerow(
        [
            "email",
            "first_name",
            "last_name",
            "phone",
            "city",
            "gender",
            "ntrp_level",
            "skill_level",
            "total_points",
            "matches_played",
            "matches_won",
            "created_at",
        ]
    )
    for player in players:
        writer.writerow(
            [
                player.user.email,
                player.user.first_name or "",
                player.user.last_name or "",
                player.user.phone or "",
                player.city or "",
                player.get_gender_display() if player.gender else "",
                player.ntrp_level,
                player.get_skill_level_display(),
                player.total_points,
                player.matches_played,
                player.matches_won,
                (
                    timezone.localtime(player.created_at).strftime("%Y-%m-%d %H:%M")
                    if player.created_at
                    else ""
                ),
            ]
        )
    return response


@login_required
@require_safe
def platform_activity_export(request: HttpRequest) -> HttpResponse:
    """Выгружает ленту активности платформы в CSV с учётом текущих фильтров.

    Args:
        request: HTTP-запрос с GET-фильтрами act_q, act_type, act_from, act_to.

    Returns:
        HttpResponse: CSV-файл со всеми событиями, удовлетворяющими фильтру.
    """
    if not (request.user.is_staff or request.user.is_superuser):
        messages.error(
            request, "Доступ к панели платформы есть только у администратора."
        )
        return redirect("home")

    qs, _is_filtered, _label, _filters = _build_platform_activity_queryset(request)

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="platform_activity.csv"'
    response.write("\ufeff")

    writer = csv.writer(response)
    writer.writerow(
        [
            "Дата",
            "Время",
            "ФИО",
            "Статус",
            "Событие",
            "Описание",
            "Сумма",
            "Валюта",
        ]
    )
    for event in qs.iterator(chunk_size=1000):
        local_dt = timezone.localtime(event.created_at)
        writer.writerow(
            [
                local_dt.strftime("%Y-%m-%d"),
                local_dt.strftime("%H:%M"),
                event.get_actor_display(),
                event.actor_role or "",
                event.get_event_type_display(),
                event.get_feed_description(),
                event.amount if event.amount is not None else "",
                event.currency if event.amount is not None else "",
            ]
        )
    return response


@require_safe
def api_cities(request: Any) -> JsonResponse:
    """
    API населённых пунктов (РФ и зарубежные страны).

    Режимы:
      1. ``GET /api/cities/?q=<query>[&country=<ISO2>]`` — автодополнение
         (города мира, пгт, сёла, деревни).
      2. ``GET /api/cities/`` — данные пунктов и игроков для интерактивной карты.
    """
    from apps.core.countries import (
        get_country_name,
        normalize_country_code,
        search_international_cities,
    )

    q = (request.GET.get("q") or "").strip()
    if not q:
        return JsonResponse(_build_cities_map_payload(), safe=False)
    if len(q) < 2:
        return JsonResponse([], safe=False)

    country_code = normalize_country_code(request.GET.get("country"), default="")
    country_label = get_country_name(country_code) if country_code else ""
    is_foreign_country = bool(country_code and country_code != "RU")

    q_cf = q.replace("ё", "е").casefold()
    seen_keys: set[str] = set()
    suggestions: list[dict[str, str]] = []

    def add_payload(payload: dict[str, str]) -> None:
        label = (payload.get("label") or payload.get("value") or "").strip()
        if not label:
            return
        key = label.replace("ё", "е").casefold()
        if key in seen_keys:
            return
        seen_keys.add(key)
        suggestions.append(payload)

    def add_raw_name(raw: str | None) -> None:
        if raw is None:
            return
        name = str(raw).strip()
        if not name or q_cf not in name.replace("ё", "е").casefold():
            return
        add_payload(
            {
                "name": name,
                "value": name,
                "label": name,
                "settlement_type": "",
                "region": "",
            }
        )

    intl_hits = search_international_cities(q, country_code=country_code)
    if is_foreign_country:
        for item in intl_hits:
            if item.get("country") == country_code:
                add_payload(item)

    visible = Q(club__isnull=True) | Q(is_open_interclub=True)
    tournament_cities = (
        filter_field_contains_ci(
            Tournament.objects.filter(visible).exclude(city__exact=""),
            "city",
            q,
            annotation="_api_t_city_l",
        )
        .values_list("city", flat=True)
        .distinct()[:40]
    )
    if not is_foreign_country:
        for tournament_city in tournament_cities:
            add_raw_name(tournament_city)

    ref_cities = filter_field_contains_ci(
        City.objects.all(),
        "name",
        q,
        annotation="_api_ref_city_l",
    )[:40]
    if is_foreign_country:
        for city in ref_cities:
            if country_label and country_label.casefold() in city.region.casefold():
                add_payload(city.suggestion_payload())
    else:
        for city in ref_cities:
            add_payload(city.suggestion_payload())

    if not country_code:
        for item in intl_hits:
            add_payload(item)

    api_key = _get_geocoder_api_key()
    if api_key and len(q) >= YANDEX_SUGGEST_MIN_QUERY and len(suggestions) < 10:
        geocode_kwargs: dict[str, Any] = {
            "api_key": api_key,
            "referer": _get_geocoder_referer(),
        }
        if country_code:
            geocode_kwargs["country_code"] = country_code
        yandex_hits = fetch_yandex_localities(q, **geocode_kwargs)
        for hit in yandex_hits:
            obj, _created = upsert_locality(
                name=str(hit["name"]),
                settlement_type=str(hit["settlement_type"]),
                region=str(hit.get("region") or ""),
                lat=hit.get("lat"),
                lng=hit.get("lng"),
            )
            add_payload(obj.suggestion_payload())

    if len(suggestions) < 10:
        if is_foreign_country:
            for tournament_city in tournament_cities:
                add_raw_name(tournament_city)
            for city in ref_cities:
                add_payload(city.suggestion_payload())
        for item in intl_hits:
            add_payload(item)

    def _priority(item: dict[str, str]) -> tuple[int, int, int, str]:
        label_norm = item["label"].replace("ё", "е").casefold()
        country_match = 0
        if is_foreign_country:
            matches_selected = item.get("country") == country_code or (
                bool(country_label)
                and country_label.casefold() in (item.get("region") or "").casefold()
            )
            country_match = 0 if matches_selected else 1
        prefix_match = 0 if label_norm.startswith(q_cf) else 1
        return (country_match, prefix_match, len(item["label"]), label_norm)

    suggestions.sort(key=_priority)
    return JsonResponse(suggestions[:10], safe=False)


@require_safe
def cities_page(request: HttpRequest) -> HttpResponse:
    """Страница городов с интерактивной картой и списком игроков."""
    cities_payload = _build_cities_map_payload()
    total_players = sum(city["players_count"] for city in cities_payload)
    most_active_city = ""
    if cities_payload:
        most_active_city = cities_payload[0]["name"]

    context = {
        "cities_count": len(cities_payload),
        "players_count": total_players,
        "most_active_city": most_active_city or "—",
        "yandex_maps_api_key": getattr(settings, "YANDEX_MAPS_API_KEY", "") or "",
    }
    return render(request, "core/cities.html", context)


@require_safe
def robots_txt(request: Any) -> HttpResponse:
    """
    Отдача robots.txt для поисковых систем.
    Разрешает индексацию, запрещает админку и платёжные переходы, указывает sitemap.
    """
    base_url = getattr(settings, "TELEGRAM_BOT_SITE_BASE_URL", "").strip()
    if not base_url:
        domain = getattr(settings, "SITE_DOMAIN", "tennisfan.ru").strip()
        base_url = f"https://{domain}"
    sitemap_url = f"{base_url.rstrip('/')}{reverse('sitemap')}"
    lines = [
        "User-agent: *",
        "Allow: /",
        "Disallow: /admin/",
        "Disallow: /payments/process/",
        "Disallow: /payments/return/",
        "Disallow: /payments/success/",
        "Disallow: /telegram/",
        "",
        f"Sitemap: {sitemap_url}",
    ]
    return HttpResponse("\n".join(lines), content_type="text/plain; charset=utf-8")


MATCH_WIDGET_PERIOD_DAYS: dict[str, int] = {
    "today": 1,
    "week": 7,
    "month": 30,
    "all": 365,
}

MATCH_WIDGET_PERIOD_LIMITS: dict[str, int] = {
    "today": 20,
    "week": 30,
    "month": 40,
    "all": 50,
}


def _parse_match_widget_period(request: HttpRequest) -> str:
    """Разобрать период фильтра виджета матчей на главной.

    Args:
        request: HTTP-запрос.

    Returns:
        Ключ периода: today, week, month или all.
    """
    period = cast(str, request.GET.get("period", "month"))
    if period not in MATCH_WIDGET_PERIOD_DAYS:
        return "month"
    return period


def _match_widget_query_params(request: HttpRequest) -> tuple[str, int, int]:
    """Вернуть период, число дней и лимит записей для виджета матчей.

    Args:
        request: HTTP-запрос.

    Returns:
        Кортеж (period, days, limit).
    """
    period = _parse_match_widget_period(request)
    return (
        period,
        MATCH_WIDGET_PERIOD_DAYS[period],
        MATCH_WIDGET_PERIOD_LIMITS[period],
    )


def _live_results_sets_won(match: Match) -> tuple[int, int]:
    """Подсчитать выигранные сеты у стороны 1 и 2.

    Args:
        match: Матч.

    Returns:
        Кортеж (сеты_п1, сеты_п2).
    """
    sets_p1 = 0
    sets_p2 = 0
    for set_index in range(1, 4):
        games_p1 = getattr(match, f"player1_set{set_index}")
        games_p2 = getattr(match, f"player2_set{set_index}")
        if games_p1 is None or games_p2 is None:
            continue
        if games_p1 > games_p2:
            sets_p1 += 1
        elif games_p2 > games_p1:
            sets_p2 += 1
    return sets_p1, sets_p2


def _live_results_winner_side(match: Match) -> str | None:
    """Определить победившую сторону матча для виджета на главной.

    Args:
        match: Завершённый матч.

    Returns:
        ``player1``, ``player2`` или None, если победитель не определён.
    """
    sets_p1, sets_p2 = _live_results_sets_won(match)
    if sets_p1 > sets_p2:
        return "player1"
    if sets_p2 > sets_p1:
        return "player2"

    if match.team1_id and match.team2_id and match.winner_team_id:
        if match.winner_team_id == match.team1_id:
            return "player1"
        if match.winner_team_id == match.team2_id:
            return "player2"
    if match.winner_id:
        if match.winner_id == match.player1_id:
            return "player1"
        if match.winner_id == match.player2_id:
            return "player2"
    delta1 = float(match.rating_delta_player1 or 0.0)
    delta2 = float(match.rating_delta_player2 or 0.0)
    if delta1 > 0 and delta2 <= 0:
        return "player1"
    if delta2 > 0 and delta1 <= 0:
        return "player2"
    return None


def _build_recent_matches(limit: int = 40, days: int = 30):
    """Последние завершённые матчи за N дней для виджета на главной."""
    from apps.tournaments.retroactive import exclude_draft_retroactive_matches

    since = timezone.now() - timedelta(days=days)
    matches = (
        exclude_draft_retroactive_matches(
            Match.objects.filter(
                status__in=[Match.MatchStatus.COMPLETED, Match.MatchStatus.WALKOVER],
                completed_datetime__gte=since,
            )
        )
        .select_related(
            "tournament__club",
            "player1__user",
            "player2__user",
            "winner__user",
            "winner_team",
            "team1__player1__user",
            "team2__player1__user",
        )
        .order_by("-completed_datetime", "-pk")[:limit]
    )
    result = []
    for m in matches:
        p1 = m.get_side1_player()
        p2 = m.get_side2_player()
        if not p1 or not p2:
            continue
        if getattr(p1, "is_bye", False) or getattr(p2, "is_bye", False):
            continue
        delta1 = m.rating_delta_player1 or 0.0
        delta2 = m.rating_delta_player2 or 0.0
        r1_after = float(p1.total_points)
        r2_after = float(p2.total_points)
        r1_before = r1_after - delta1
        r2_before = r2_after - delta2
        n1_after = float(rating_to_ntrp_level(r1_after))
        n2_after = float(rating_to_ntrp_level(r2_after))
        n1_before = float(rating_to_ntrp_level(r1_before))
        n2_before = float(rating_to_ntrp_level(r2_before))
        n1_delta = round(n1_after - n1_before, 2)
        n2_delta = round(n2_after - n2_before, 2)
        avatar1_thumb, avatar1_full = avatar_urls(getattr(p1, "avatar", None))
        avatar2_thumb, avatar2_full = avatar_urls(getattr(p2, "avatar", None))
        avatar1 = avatar1_full or None
        avatar2 = avatar2_full or None
        result.append(
            {
                "id": m.pk,
                "player1": m.get_player1_display(),
                "player2": m.get_player2_display(),
                "p1_avatar": avatar1,
                "p1_avatar_thumb": avatar1_thumb or None,
                "p2_avatar": avatar2,
                "p2_avatar_thumb": avatar2_thumb or None,
                "score": m.score_display,
                "score_column": (m.score_display or "—").replace(" ", "\n"),
                "p1_ntrp": n1_after,
                "p1_ntrp_delta": n1_delta,
                "p1_rating": r1_after,
                "p1_rating_delta": round(delta1, 1),
                "p2_ntrp": n2_after,
                "p2_ntrp_delta": n2_delta,
                "p2_rating": r2_after,
                "p2_rating_delta": round(delta2, 1),
                "date": (
                    m.completed_datetime.strftime("%d.%m.%Y")
                    if m.completed_datetime
                    else ""
                ),
                "club_name": (
                    m.tournament.club.name
                    if m.tournament_id and m.tournament and m.tournament.club_id
                    else ""
                ),
                "match_url": f"/tournaments/match/{m.pk}/",
                "winner_side": _live_results_winner_side(m),
            }
        )
    return result


def _build_upcoming_matches(limit: int = 40, days: int = 30):
    """Предстоящие матчи на ближайшие N дней для виджета на главной.

    Дата матча берётся из scheduled_datetime, а если его нет — из deadline
    (так создаются большинство турнирных матчей).
    """
    from apps.tournaments.retroactive import exclude_draft_retroactive_matches

    now = timezone.now()
    until = now + timedelta(days=days)
    matches = (
        exclude_draft_retroactive_matches(
            Match.objects.filter(
                status__in=[Match.MatchStatus.SCHEDULED, Match.MatchStatus.IN_PROGRESS],
            )
        )
        .annotate(event_datetime=Coalesce("scheduled_datetime", "deadline"))
        .filter(
            event_datetime__gte=now,
            event_datetime__lte=until,
        )
        .select_related(
            "tournament__club",
            "player1__user",
            "player2__user",
            "team1__player1__user",
            "team2__player1__user",
        )
        .order_by("event_datetime", "pk")[:limit]
    )
    result: list[dict[str, Any]] = []
    for m in matches:
        p1 = m.get_side1_player()
        p2 = m.get_side2_player()
        if not p1 or not p2:
            continue
        if getattr(p1, "is_bye", False) or getattr(p2, "is_bye", False):
            continue
        avatar1_thumb, avatar1_full = avatar_urls(getattr(p1, "avatar", None))
        avatar2_thumb, avatar2_full = avatar_urls(getattr(p2, "avatar", None))
        avatar1 = avatar1_full or None
        avatar2 = avatar2_full or None
        event_dt = m.event_datetime
        result.append(
            {
                "id": m.pk,
                "player1": m.get_player1_display(),
                "player2": m.get_player2_display(),
                "p1_avatar": avatar1,
                "p1_avatar_thumb": avatar1_thumb or None,
                "p2_avatar": avatar2,
                "p2_avatar_thumb": avatar2_thumb or None,
                "score": "—",
                "score_column": "—",
                "p1_ntrp": float(rating_to_ntrp_level(p1.total_points or 0)),
                "p1_ntrp_delta": 0.0,
                "p1_rating": float(p1.total_points),
                "p1_rating_delta": 0.0,
                "p2_ntrp": float(rating_to_ntrp_level(p2.total_points or 0)),
                "p2_ntrp_delta": 0.0,
                "p2_rating": float(p2.total_points),
                "p2_rating_delta": 0.0,
                "date": (
                    timezone.localtime(event_dt).strftime("%d.%m.%Y %H:%M")
                    if event_dt
                    else ""
                ),
                "club_name": (
                    m.tournament.club.name
                    if m.tournament_id and m.tournament and m.tournament.club_id
                    else ""
                ),
                "match_url": f"/tournaments/match/{m.pk}/",
            }
        )
    return result


def _build_live_results_fallback_cards() -> list[dict[str, str]]:
    """Формирует информационные карточки для виджета, когда нет сыгранных матчей."""
    cards: list[dict[str, str]] = []

    best_player = (
        Player.objects.filter(is_verified=True, is_bye=False)
        .select_related("user")
        .order_by("-total_points")
        .first()
    )
    if best_player:
        cards.append(
            {
                "title": "Лучший игрок платформы",
                "description": f"{best_player} — {best_player.total_points:.1f} рейтинговых очков.",
                "cta_label": "Открыть рейтинг",
                "cta_url": reverse("rating"),
            }
        )

    best_club_player = (
        Player.objects.filter(
            is_verified=True,
            is_bye=False,
            user__club_memberships__status=ClubMemberStatus.ACTIVE,
        )
        .select_related("user")
        .order_by("-total_points")
        .first()
    )
    if best_club_player:
        cards.append(
            {
                "title": "Лидер среди игроков клубов",
                "description": f"{best_club_player} — {best_club_player.total_points:.1f} очков.",
                "cta_label": "Смотреть профиль",
                "cta_url": reverse("profile", kwargs={"pk": best_club_player.pk}),
            }
        )

    newest_court = Court.objects.filter(is_active=True).order_by("-created_at").first()
    if newest_court:
        cards.append(
            {
                "title": "Новый корт на платформе",
                "description": f"{newest_court.name}, {newest_court.city}.",
                "cta_label": "Все корты",
                "cta_url": reverse("court_list"),
            }
        )

    nearest_tournament = (
        Tournament.objects.filter(
            status=TournamentStatus.UPCOMING,
            start_date__gte=timezone.localdate(),
        )
        .filter(models.Q(club__isnull=True) | models.Q(is_open_interclub=True))
        .order_by("start_date")
        .first()
    )
    if nearest_tournament:
        cards.append(
            {
                "title": "Ближайший турнир",
                "description": (
                    f"{nearest_tournament.name} — старт "
                    f"{nearest_tournament.start_date:%d.%m.%Y}."
                ),
                "cta_label": "Перейти к турниру",
                "cta_url": reverse(
                    "tournament_detail", kwargs={"slug": nearest_tournament.slug}
                ),
            }
        )

    latest_news = News.objects.filter(is_published=True).order_by("-created_at").first()
    if latest_news:
        cards.append(
            {
                "title": "Свежая новость",
                "description": latest_news.title,
                "cta_label": "Читать новость",
                "cta_url": reverse("news_detail", kwargs={"slug": latest_news.slug}),
            }
        )

    if not cards:
        cards.append(
            {
                "title": "Матчи скоро появятся",
                "description": (
                    "Сейчас нет завершённых матчей за последние 90 дней. "
                    "Проверьте турниры и запланируйте игру."
                ),
                "cta_label": "Перейти к турнирам",
                "cta_url": reverse("tournament_list"),
            }
        )

    return cards[:4]


def _home_public_cache(key: str, builder, timeout: int):
    """Кэширует общий публичный блок главной страницы в Redis вне тестов.

    В тестовом окружении (``settings.TESTING=True``) всегда вызывает ``builder``
    напрямую, чтобы интеграционные тесты видели свежие фикстуры без ручного
    ``cache.clear()``.

    Args:
        key: Ключ кэша.
        builder: Функция без аргументов, возвращающая данные блока.
        timeout: Время жизни кэша в секундах.

    Returns:
        Результат ``builder()`` из кэша либо свежевычисленный.
    """
    if getattr(settings, "TESTING", False):
        return builder()
    return cache.get_or_set(key, builder, timeout=timeout)


def home(request):
    """Home page view. Формирование сеток по дедлайну выполняется по cron (generate_brackets_past_deadlines)."""
    tournaments = (
        Tournament.objects.filter(
            status__in=[TournamentStatus.UPCOMING, TournamentStatus.ACTIVE],
        )
        .annotate(
            participants_count=Count("participants", distinct=True),
            teams_count=Count("teams", distinct=True),
            full_teams_count_annotated=Count(
                "teams",
                filter=Q(teams__player2__isnull=False),
                distinct=True,
            ),
        )
        .select_related("court", "club")
        .prefetch_related(
            "participants__user",
            "allowed_categories",
            "teams__player1__user",
            "teams__player2__user",
        )
    )

    city = (request.GET.get("city") or "").strip()
    category = request.GET.get("category", "")
    gender = request.GET.get("gender", "")
    duration = request.GET.get("duration", "")
    club_filter = (request.GET.get("club") or "").strip()
    from apps.core.sports import Sport, parse_sport_filter

    home_sport = parse_sport_filter(request.GET.get("sport"))

    if city:
        tournaments = filter_field_contains_ci(
            tournaments, "city", city, annotation="_home_tm_city_l"
        )
    if category:
        tournaments = tournaments.filter(
            allowed_categories__category=category
        ).distinct()
    if gender:
        tournaments = tournaments.filter(gender=gender)
    if duration:
        tournaments = tournaments.filter(duration=duration)
    if home_sport != "all":
        tournaments = tournaments.filter(sport=home_sport)
    if club_filter == CLUB_FILTER_PLATFORM:
        tournaments = tournaments.filter(club__isnull=True)
    elif club_filter == CLUB_FILTER_CLUB_ONLY:
        tournaments = tournaments.filter(club__isnull=False)
    elif club_filter:
        tournaments = tournaments.filter(club__slug=club_filter)

    tournaments = order_tournaments_active_first(tournaments)

    paginator = Paginator(tournaments, 7)
    page_number = request.GET.get("page")
    tournaments_page = paginator.get_page(page_number)

    pending_join_club_ids, member_club_ids = (
        load_user_club_ids_for_platform_tournaments(request.user)
    )
    for tournament in tournaments_page.object_list:
        if tournament.is_doubles():
            current_count = int(getattr(tournament, "full_teams_count_annotated", 0))
            max_slots = tournament.max_teams
        else:
            current_count = int(getattr(tournament, "participants_count", 0))
            max_slots = tournament.max_participants
        tournament.current_slots_count = current_count
        tournament.is_full_annotated = bool(max_slots and current_count >= max_slots)
    attach_home_tournament_rows(
        tournaments_page.object_list,
        request.user,
        pending_join_club_ids=pending_join_club_ids,
        member_club_ids=member_club_ids,
    )

    # Получаем топ игроков по рейтинговому баллу (победы → матчи → стаж)
    def _build_top_players() -> list[Player]:
        from apps.tournaments.season_utils import annotate_season_pts
        from apps.users.ranking import order_by_ranking
        from apps.users.ranking_cards import prepare_ranking_cards

        rating_visibility_filter = Q(is_verified=True) | ~Q(avatar="")
        if home_sport != Sport.PADEL:
            rating_visibility_filter &= Q(tennis_entry_level_set=True) | Q(
                matches_played__gt=0
            )
        rating_players = (
            Player.objects.filter(
                is_bye=False,
                is_hidden_on_home=False,
            )
            .filter(rating_visibility_filter)
            .select_related(
                "user",
                "user__subscription",
                "user__subscription__tier",
                "season_points",
            )
        )

        if home_sport == Sport.PADEL:
            from apps.tournaments.models import SportSeasonPoints
            from apps.users.models import PlayerSportProfile
            from apps.users.sport_rating import apply_profile_to_player

            padel_season_pts = SportSeasonPoints.objects.filter(
                player_id=OuterRef("pk"),
                sport=Sport.PADEL,
            ).values("current_season_points")[:1]
            rating_players = rating_players.filter(
                sport_profiles__sport=Sport.PADEL,
            ).annotate(
                season_pts=Coalesce(
                    Subquery(padel_season_pts, output_field=IntegerField()),
                    Value(0),
                )
            )
            players = list(order_by_ranking(rating_players, Sport.PADEL)[:10])
            padel_profiles = {
                profile.player_id: profile
                for profile in PlayerSportProfile.objects.filter(
                    sport=Sport.PADEL,
                    player_id__in=[player.pk for player in players],
                )
            }
            for player in players:
                profile = padel_profiles.get(player.pk)
                if profile is not None:
                    apply_profile_to_player(player, profile)
        else:
            players = list(
                order_by_ranking(
                    annotate_season_pts(rating_players),
                    Sport.TENNIS,
                )[:10]
            )

        prepare_ranking_cards(players, home_sport)
        return players

    top_players = _home_public_cache(
        f"home_top_players:v2:{home_sport}",
        _build_top_players,
        timeout=60,
    )

    _, recent_days, recent_limit = _match_widget_query_params(request)
    upcoming_days = recent_days
    upcoming_limit = recent_limit
    recent_matches = _home_public_cache(
        f"home_recent_matches:v1:{recent_days}:{recent_limit}",
        lambda: _build_recent_matches(limit=recent_limit, days=recent_days),
        timeout=45,
    )
    upcoming_matches = _home_public_cache(
        f"home_upcoming_matches:v1:{upcoming_days}:{upcoming_limit}",
        lambda: _build_upcoming_matches(limit=upcoming_limit, days=upcoming_days),
        timeout=45,
    )
    live_results_fallback_cards = _home_public_cache(
        "home_live_fallback_cards:v1",
        _build_live_results_fallback_cards,
        timeout=300,
    )

    # Метрики для Hero-блока
    def format_number(num):
        """Форматирует число с пробелами для тысяч."""
        return f"{num:,}".replace(",", " ")

    def _build_hero_stats() -> dict[str, str]:
        from apps.tournaments.retroactive import exclude_draft_retroactive_matches

        # Важно: считаем города той же логикой, что и страница /cities,
        # чтобы не было рассинхрона между карточками и метрикой на главной.
        cities_count = len(_build_cities_map_payload())
        return {
            "players_count": format_number(
                Player.objects.filter(is_bye=False, is_verified=True).count()
            ),
            "matches_count": format_number(
                exclude_draft_retroactive_matches(
                    Match.objects.filter(
                        status__in=[
                            Match.MatchStatus.COMPLETED,
                            Match.MatchStatus.WALKOVER,
                        ]
                    )
                ).count()
            ),
            "cities_count": format_number(cities_count),
            "courts_count": format_number(Court.objects.filter(is_active=True).count()),
            "coaches_count": format_number(
                Coach.objects.filter(is_active=True).count()
            ),
        }

    hero_stats = cache.get_or_set("home_hero_stats:v4", _build_hero_stats, timeout=300)
    home_city_counters = build_home_city_counters(
        city=viewer_city(request.user),
        tournaments_seen_at=parse_seen_at(request.COOKIES.get(TOURNAMENTS_SEEN_COOKIE)),
        sparrings_seen_at=parse_seen_at(request.COOKIES.get(SPARRINGS_SEEN_COOKIE)),
        exclude_player_id=viewer_player_id(request.user),
    )

    home_activity_events = get_public_home_activity_events()
    home_activity_seen_id = parse_home_activity_seen_id(
        request.COOKIES.get(HOME_ACTIVITY_SEEN_COOKIE)
    )
    home_activity_new_count = annotate_home_activity_new_events(
        home_activity_events,
        seen_id=home_activity_seen_id,
    )
    home_activity_latest_id = latest_home_activity_event_id(home_activity_events)
    club_choices = _home_public_cache(
        "home_club_choices:v1",
        lambda: list(club_filter_choices_for_tournament_lists()),
        timeout=120,
    )
    email_delivery_banner = EmailDeliveryBanner.load()

    context = {
        "filtered_tournaments": tournaments_page.object_list,
        "tournaments_page": tournaments_page,
        "top_players": top_players,
        "home_sport": home_sport,
        "sport_choices": Sport.choices,
        "recent_matches": recent_matches,
        "recent_matches_json": json.dumps(recent_matches, default=str),
        "upcoming_matches_json": json.dumps(upcoming_matches, default=str),
        "live_results_fallback_cards_json": json.dumps(
            live_results_fallback_cards, default=str
        ),
        "latest_news": News.objects.filter(is_published=True)[:4],
        "hero_stats": hero_stats,
        "home_city_counters": home_city_counters,
        "current_filters": {
            "city": city,
            "category": category,
            "gender": gender,
            "duration": duration,
            "club": club_filter,
        },
        "category_choices": SkillLevel.choices,
        "gender_choices": TournamentGender.choices,
        "duration_choices": TournamentDuration.choices,
        "club_filter_choices": club_choices,
        "home_filter_chips": build_home_filter_chips(
            city=city,
            category=category,
            gender=gender,
            duration=duration,
            club_filter=club_filter,
            category_choices=SkillLevel.choices,
            gender_choices=TournamentGender.choices,
            duration_choices=TournamentDuration.choices,
            club_choices=club_choices,
        ),
        "home_activity_events": home_activity_events,
        "home_activity_new_count": home_activity_new_count,
        "home_activity_new_label": format_new_home_activity_label(
            home_activity_new_count
        ),
        "home_activity_latest_id": home_activity_latest_id,
        "home_activity_seen_cookie": HOME_ACTIVITY_SEEN_COOKIE,
        "technical_works_banner_enabled": TechnicalWorksBanner.load().is_enabled,
        "email_delivery_banner_enabled": email_delivery_banner.is_enabled,
        "email_delivery_banner_text": email_delivery_banner.message,
    }

    xhr_partials = {
        "tournaments": "core/_home_tournaments.html",
        "sport": "core/_home_sport.html",
    }
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        template_name = xhr_partials.get(
            request.GET.get("partial") or "", "core/home.html"
        )
    else:
        template_name = "core/home.html"
    response = render(request, template_name, context)

    if home_activity_seen_id is None and home_activity_latest_id:
        set_home_activity_seen_cookie(
            response,
            home_activity_latest_id,
            secure=request.is_secure(),
        )
    return response


@require_safe
def api_recent_matches(request: HttpRequest) -> JsonResponse:
    """API: последние матчи для виджета на главной с фильтром по периоду."""
    period, days, limit = _match_widget_query_params(request)
    matches = _build_recent_matches(limit=limit, days=days)
    return JsonResponse({"matches": matches, "period": period})


@require_safe
def api_upcoming_matches(request: HttpRequest) -> JsonResponse:
    """API: предстоящие матчи для виджета на главной с фильтром по периоду."""
    period, days, limit = _match_widget_query_params(request)
    matches = _build_upcoming_matches(limit=limit, days=days)
    return JsonResponse({"matches": matches, "period": period})


def rating(request):
    """Player rating page - сортировка по сезонным очкам."""
    from apps.core.sports import Sport, parse_sport_filter
    from apps.tournaments.season_utils import get_current_season

    city = request.GET.get("city", "")
    rating_sport = parse_sport_filter(request.GET.get("sport"))
    skill_level = request.GET.get("skill_level", "") or request.GET.get("category", "")
    search = " ".join(request.GET.get("q", "").split())

    current_season = get_current_season()

    # Получаем игроков с сезонными очками (исключаем служебного игрока "Свободный круг")
    rating_visibility_filter = Q(is_verified=True) | ~Q(avatar="")
    if rating_sport != Sport.PADEL:
        rating_visibility_filter &= Q(tennis_entry_level_set=True) | Q(
            matches_played__gt=0
        )
    players = (
        Player.objects.filter(is_bye=False)
        .filter(rating_visibility_filter)
        .select_related(
            "user", "user__subscription", "user__subscription__tier", "season_points"
        )
    )

    if city:
        players = filter_field_contains_ci(
            players, "city", city, annotation="_rating_pl_city_l"
        )
    if skill_level and rating_sport == Sport.PADEL:
        players = players.filter(
            sport_profiles__sport=Sport.PADEL,
            sport_profiles__skill_level=skill_level,
        )
    elif skill_level:
        players = players.filter(skill_level=skill_level)
    elif rating_sport == Sport.PADEL:
        players = players.filter(sport_profiles__sport=Sport.PADEL)
    if search:
        players = players.filter(
            build_contains_all_words_q(search, ("user__first_name", "user__last_name"))
        )

    from apps.tournaments.season_utils import annotate_season_pts
    from apps.users.ranking import order_by_ranking

    if rating_sport == Sport.PADEL:
        from apps.tournaments.models import SportSeasonPoints

        padel_season_pts = SportSeasonPoints.objects.filter(
            player_id=OuterRef("pk"),
            sport=Sport.PADEL,
        ).values("current_season_points")[:1]
        players = players.annotate(
            season_pts=Coalesce(
                Subquery(padel_season_pts, output_field=IntegerField()),
                Value(0),
            )
        )
        players = order_by_ranking(players, Sport.PADEL)
    else:
        players = order_by_ranking(annotate_season_pts(players), Sport.TENNIS)

    paginator = Paginator(players, 50)
    page_number = request.GET.get("page")
    players_page = paginator.get_page(page_number)

    # Диаграмма идёт в том же порядке, что и список: по рейтинговому баллу.
    ranked_players = list(players_page.object_list)
    players_page.object_list = ranked_players
    if rating_sport == Sport.PADEL:
        from apps.users.models import PlayerSportProfile
        from apps.users.sport_rating import apply_profile_to_player

        padel_profiles = {
            profile.player_id: profile
            for profile in PlayerSportProfile.objects.filter(
                sport=Sport.PADEL,
                player_id__in=[player.pk for player in ranked_players],
            )
        }
        for player in ranked_players:
            profile = padel_profiles.get(player.pk)
            if profile is not None:
                apply_profile_to_player(player, profile)

    from apps.users.ranking_cards import prepare_ranking_cards

    prepare_ranking_cards(
        ranked_players,
        rating_sport,
        start_position=players_page.start_index(),
        has_podium=not search,
    )

    city_options = (
        Player.objects.exclude(city__exact="")
        .values_list("city", flat=True)
        .distinct()
        .order_by("city")
    )

    max_fan_points = max(
        (float(player.total_points or 0) for player in ranked_players),
        default=0.0,
    )
    rating_data: list[dict[str, object]] = []
    for player in ranked_players:
        points = float(player.total_points or 0)
        share = round((points / max_fan_points) * 100, 1) if max_fan_points > 0 else 0.0
        rating_data.append(
            {
                "pk": player.pk,
                "name": str(player),
                "points": points,
                "rank": player.position,
                "skill_level": player.get_skill_level_display(),
                "avatar_url": player.avatar.url if player.avatar else "",
                "profile_url": reverse("profile", kwargs={"pk": player.pk}),
                "share": share,
            }
        )

    context = {
        "players": players_page,
        "players_page": players_page,
        "rating_data": rating_data,
        "current_city": city,
        "current_skill_level": skill_level,
        "search_query": search,
        "city_options": list(city_options),
        "skill_level_choices": SkillLevel.choices,
        "current_season_display": f"{current_season.name} {current_season.year}",
        "current_sport": rating_sport,
        "sport_choices": Sport.choices,
    }
    return render(request, "core/rating.html", context)


def hall_of_fame(request):
    """Зал Славы - архив результатов сезонов."""
    season_filter = request.GET.get("season", "")

    # Получаем все уникальные сезоны из архива
    seasons = (
        SeasonArchive.objects.values("season_name", "season_year")
        .distinct()
        .order_by("-season_year", "-season_name")
    )

    # Если выбран конкретный сезон, фильтруем
    if season_filter:
        parts = season_filter.split("_")
        if len(parts) == 2:
            try:
                season_name = "Зима" if parts[0] == "winter" else "Лето"
                season_year = int(parts[1])
                archives = (
                    SeasonArchive.objects.filter(
                        season_name=season_name,
                        season_year=season_year,
                    )
                    .select_related("player", "player__user")
                    .order_by("final_rank", "-final_points")
                )
            except (ValueError, KeyError):
                archives = SeasonArchive.objects.none()
        else:
            archives = SeasonArchive.objects.none()
    else:
        # Показываем последний сезон по умолчанию
        if seasons:
            last_season = seasons[0]
            archives = (
                SeasonArchive.objects.filter(
                    season_name=last_season["season_name"],
                    season_year=last_season["season_year"],
                )
                .select_related("player", "player__user")
                .order_by("final_rank", "-final_points")
            )
        else:
            archives = SeasonArchive.objects.none()

    # Формируем список сезонов для выпадающего списка
    season_list = []
    for s in seasons:
        season_key = (
            f"{'winter' if s['season_name'] == 'Зима' else 'summer'}_{s['season_year']}"
        )
        season_display = f"{s['season_name']} {s['season_year']}"
        season_list.append(
            {
                "key": season_key,
                "display": season_display,
                "name": s["season_name"],
                "year": s["season_year"],
            }
        )

    context = {
        "archives": archives,
        "seasons": season_list,
        "current_season": season_filter,
    }
    return render(request, "core/hall_of_fame.html", context)


def results(request):
    """Match results page."""
    from apps.tournaments.retroactive import exclude_draft_retroactive_matches

    matches = (
        exclude_draft_retroactive_matches(
            Match.objects.filter(status=Match.MatchStatus.COMPLETED)
        )
        .select_related(
            "player1__user",
            "player2__user",
            "winner__user",
            "tournament",
            "tournament__club",
        )
        .order_by("-completed_datetime")[:50]
    )
    return render(request, "core/results.html", {"matches": matches})


def _is_html_content(text: str) -> bool:
    """Проверяет, похож ли текст на HTML (есть теги), чтобы не применять linebreaks."""
    if not text or "<" not in text:
        return False
    return bool(re.search(r"<\s*[a-zA-Z]", text))


def rules(request):
    """Rules page: tournament formats (одноэтапная сетка, олимпийская, круговой) with detailed descriptions. Content is editable via admin (RulesSection)."""
    rules_content = {}
    for s in RulesSection.objects.all():
        body = s.body or ""
        if body and not _is_html_content(body):
            body = linebreaks(body)
        rules_content[s.slug] = body
    return render(request, "core/rules.html", {"rules_content": rules_content})


def _get_or_create_guest_session_key(request: HttpRequest) -> str:
    """Возвращает постоянный идентификатор гостя внутри подписанной сессии."""
    token = request.session.get("support_guest_token")
    if not token:
        token = uuid4().hex
        request.session["support_guest_token"] = token
    return str(token)


def _build_support_author(
    request: HttpRequest,
    *,
    guest_name: str,
    guest_email: str,
) -> SupportAuthor:
    """Собрать автора обращения для сервисного слоя."""
    if request.user.is_authenticated:
        return SupportAuthor(
            user_id=request.user.id,
            guest_email="",
            guest_name="",
            guest_session_key="",
        )

    return SupportAuthor(
        user_id=None,
        guest_email=guest_email,
        guest_name=guest_name,
        guest_session_key=_get_or_create_guest_session_key(request),
    )


@login_required
@require_http_methods(["GET", "POST"])
def support_feedback(request):
    """
    Форма обратной связи.
    """
    if request.method == "GET":
        initial = {}
        subject = (request.GET.get("subject") or "").strip()
        message = (request.GET.get("message") or "").strip()
        if subject:
            initial["subject"] = subject[:200]
        if message:
            initial["message"] = message
        form = FeedbackForm(initial=initial)
        return render(request, "core/support_feedback.html", {"form": form})

    form = FeedbackForm(request.POST)
    if not form.is_valid():
        return render(request, "core/support_feedback.html", {"form": form})

    subject = (form.cleaned_data.get("subject") or "").strip()
    message = (form.cleaned_data.get("message") or "").strip()
    author = _build_support_author(request, guest_name="", guest_email="")
    support_message = create_user_message(
        author=author,
        text=message,
        subject=subject,
    )
    send_admin_support_notification(support_message)

    return render(
        request,
        "core/support_feedback_success.html",
        {"telegram_binding_url": None},
    )


@require_http_methods(["POST"])
def support_feedback_submit(request):
    """
    API для виджета: создать сообщение и уведомить администратора по email.
    """
    try:
        if request.content_type and "application/json" in request.content_type:
            data = json.loads(request.body or "{}")
        else:
            data = request.POST
        if not hasattr(data, "get") or any(
            not isinstance(data.get(key, ""), str)
            for key in (
                "message",
                "subject",
                "guest_name",
                "guest_contact",
                "kind",
                "page_url",
                "guest_website",
                "smart_token",
            )
        ):
            return JsonResponse(
                {"success": False, "error": "Неверный формат запроса."}, status=400
            )
        message = (data.get("message") or "").strip()
        subject = (data.get("subject") or "").strip()
        guest_name = (data.get("guest_name") or "").strip()
        guest_contact = (data.get("guest_contact") or "").strip().lower()
        guest_website = (data.get("guest_website") or "").strip()
        smart_token = (data.get("smart_token") or "").strip()
    except (json.JSONDecodeError, TypeError):
        return JsonResponse(
            {"success": False, "error": "Неверный формат запроса"}, status=400
        )

    if not message:
        return JsonResponse(
            {"success": False, "error": "Введите сообщение."}, status=400
        )

    # Скрытое поле honeypot: обычные пользователи его не видят и не заполняют.
    if guest_website:
        logger.warning("support: honeypot rejected | ip=%s", get_client_ip(request))
        return JsonResponse(
            {
                "success": True,
                "message_id": None,
                "bug_report": None,
                "bug_reply_to": None,
                "attachments": [],
            }
        )

    previous_thread: SupportThread | None = None
    # Контакты уже известного гостя сохраняются при повторном открытии чата.
    if not request.user.is_authenticated:
        previous_thread = SupportThread.objects.filter(
            pk=request.session.get("feedback_thread_id"),
            user__isnull=True,
            guest_session_key=request.session.get("support_guest_token", ""),
        ).first()
        if previous_thread and previous_thread.guest_session_key:
            guest_name = guest_name or previous_thread.guest_name
            guest_contact = guest_contact or previous_thread.guest_email
        if not guest_name:
            return JsonResponse(
                {"success": False, "error": "Введите ваше имя."}, status=400
            )
        if not guest_contact:
            return JsonResponse(
                {"success": False, "error": "Введите email для обратной связи."},
                status=400,
            )
        try:
            validate_email(guest_contact)
        except ValidationError:
            return JsonResponse(
                {"success": False, "error": "Введите корректный email."}, status=400
            )

    user_id = request.user.id if request.user.is_authenticated else None
    guest_session_key = (
        "" if user_id is not None else _get_or_create_guest_session_key(request)
    )
    if not consume_support_rate_limit(
        request, user_id=user_id, session_key=guest_session_key
    ):
        logger.warning(
            "support: rate limit rejected | user_id=%s ip=%s",
            user_id,
            get_client_ip(request),
        )
        return JsonResponse(
            {"success": False, "error": RATE_LIMIT_ERROR_MESSAGE}, status=429
        )

    # Капча нужна только гостю при первом сообщении в новой сессии.
    if (
        user_id is None
        and previous_thread is None
        and captcha_enabled()
        and not verify_smartcaptcha(smart_token, ip=get_client_ip(request))
    ):
        logger.warning("support: captcha rejected | ip=%s", get_client_ip(request))
        return JsonResponse(
            {"success": False, "error": CAPTCHA_ERROR_MESSAGE}, status=400
        )

    author = _build_support_author(
        request,
        guest_name=guest_name,
        guest_email=guest_contact,
    )
    try:
        from .support_reports import create_support_submission

        support_message = create_support_submission(
            author=author,
            text=message,
            subject=subject,
            files=request.FILES.getlist("attachments"),
            is_bug=data.get("kind") == "bug",
            page_url=str(data.get("page_url") or ""),
        )
        if not request.user.is_authenticated:
            request.session["feedback_thread_id"] = support_message.thread_id
            request.session.modified = True
    except ValidationError as exc:
        return JsonResponse(
            {"success": False, "error": " ".join(exc.messages)}, status=400
        )
    except Exception as exc:
        logger.exception("support_feedback_submit failed: %s", exc)
        return JsonResponse({"success": False, "error": "Ошибка отправки."}, status=500)

    try:
        send_admin_support_notification(support_message)
    except Exception:
        logger.exception(
            "Не удалось отправить уведомление о сохранённом обращении поддержки"
        )

    from .support_reports import message_details

    payload = {
        "success": True,
        "message_id": support_message.pk,
        **message_details(support_message),
    }
    return JsonResponse(payload)


@require_http_methods(["GET"])
def feedback(request):
    """Редирект на форму обратной связи (новая система)."""
    return redirect("support_feedback")


@require_http_methods(["POST"])
def feedback_submit(request):
    """
    API виджета: использует новую систему SupportMessage и возвращает telegram_binding_url при необходимости.
    Поддерживает как зарегистрированных пользователей, так и гостей.
    """
    return support_feedback_submit(request)


@require_safe
def feedback_threads(request):
    """
    API: список сообщений одного диалога для виджета.
    """
    from .support_reports import message_details

    threads = []
    support_thread: SupportThread | None = None

    if request.user.is_authenticated:
        support_thread = (
            SupportThread.objects.filter(user=request.user)
            .order_by("-last_message_at")
            .first()
        )
    else:
        thread_id = request.session.get("feedback_thread_id")
        if thread_id:
            support_thread = SupportThread.objects.filter(pk=thread_id).first()

    current_thread = []
    if support_thread:
        messages_qs = (
            support_thread.messages.select_related("bug_report")
            .prefetch_related("attachments")
            .order_by("-created_at", "-pk")[:200]
        )
        for message in reversed(list(messages_qs)):
            current_thread.append(
                {
                    "id": message.pk,
                    **message_details(message),
                    "text": message.text,
                    "is_from_admin": message.is_from_admin,
                    "created_at": message.created_at.isoformat(),
                    "edited_at": (
                        message.edited_at.isoformat() if message.edited_at else None
                    ),
                    "is_edited": bool(message.edited_at),
                    "can_edit": (
                        (not message.is_from_admin)
                        and (
                            (
                                request.user.is_authenticated
                                and message.user_id == request.user.id
                            )
                            or (
                                (not request.user.is_authenticated)
                                and support_thread is not None
                                and support_thread.id
                                == request.session.get("feedback_thread_id")
                            )
                        )
                        and can_edit_support_message(message)
                    ),
                }
            )
        mark_thread_read_by_user(support_thread)

    if current_thread:
        threads.append({"messages": current_thread})
    return JsonResponse(
        {
            "threads": threads,
            "unread_count": get_unread_count_for_user(thread=support_thread),
        }
    )


@require_safe
def feedback_unread_count(request: HttpRequest) -> JsonResponse:
    """Вернуть количество непрочитанных ответов поддержки для текущего пользователя."""
    thread: SupportThread | None = None
    if request.user.is_authenticated:
        thread = (
            SupportThread.objects.filter(user=request.user)
            .order_by("-last_message_at")
            .first()
        )
    else:
        thread_id = request.session.get("feedback_thread_id")
        if thread_id:
            thread = SupportThread.objects.filter(pk=thread_id).first()
    return JsonResponse({"count": get_unread_count_for_user(thread=thread)})


@login_required
def support_admin_list(request: HttpRequest) -> HttpResponse:
    """Список диалогов поддержки для администратора."""
    if not (request.user.is_staff or request.user.is_superuser):
        messages.error(
            request, "Доступ к разделу поддержки есть только у администратора."
        )
        return redirect("home")

    threads = get_threads_for_admin(limit=200)
    context = {
        "threads": threads,
        "support_unread_count": get_unread_count_for_admin(),
    }
    return render(request, "core/support_admin_list.html", context)


@login_required
def support_admin_thread(request: HttpRequest, thread_id: int) -> HttpResponse:
    """Страница диалога поддержки для администратора."""
    if not (request.user.is_staff or request.user.is_superuser):
        messages.error(
            request, "Доступ к разделу поддержки есть только у администратора."
        )
        return redirect("home")

    thread = (
        SupportThread.objects.select_related("user", "user__player")
        .filter(pk=thread_id)
        .first()
    )
    if thread is None:
        messages.error(request, "Диалог не найден.")
        return redirect("support_admin_list")

    mark_thread_read_by_admin(thread)
    messages_list = list(
        thread.messages.select_related(
            "bug_report",
            "bug_reply_to",
            "user",
            "user__player",
        )
        .prefetch_related("attachments")
        .order_by("created_at")
    )
    for item in messages_list:
        item.can_edit = bool(item.is_from_admin and can_edit_support_message(item))
        item.can_delete = bool(item.is_from_admin and can_delete_support_message(item))

    context = {
        "thread": thread,
        "messages_list": messages_list,
    }
    return render(request, "core/support_admin_thread.html", context)


@login_required
@require_http_methods(["POST"])
def support_admin_reply(request: HttpRequest) -> JsonResponse:
    """API отправки ответа администратора по диалогу поддержки."""
    if not (request.user.is_staff or request.user.is_superuser):
        return JsonResponse({"success": False, "error": "forbidden"}, status=403)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        payload = request.POST

    try:
        thread_id = int(payload.get("thread_id") or 0)
        text = str(payload.get("text") or "").strip()
    except (AttributeError, TypeError, ValueError):
        return JsonResponse({"success": False, "error": "Неверные данные."}, status=400)
    if not thread_id or not text or len(text) > 6000:
        return JsonResponse({"success": False, "error": "Неверные данные."}, status=400)

    thread = SupportThread.objects.filter(pk=thread_id).first()
    if thread is None:
        return JsonResponse(
            {"success": False, "error": "Диалог не найден."}, status=404
        )

    report_id = payload.get("bug_report_id")
    if report_id:
        from .models import BugReport
        from .support_reports import reply_to_report

        if (
            not str(report_id).isdecimal()
            or not BugReport.objects.filter(
                pk=report_id, message__thread=thread
            ).exists()
        ):
            return JsonResponse(
                {
                    "success": False,
                    "error": "Сообщение об ошибке не найдено в этом диалоге.",
                },
                status=400,
            )
        try:
            message = reply_to_report(
                actor=request.user, report_id=int(report_id), text=text
            )
        except ValidationError as exc:
            return JsonResponse(
                {"success": False, "error": " ".join(exc.messages)}, status=400
            )
    else:
        message = create_admin_reply(thread=thread, text=text)
    send_user_support_reply_async(message)
    return JsonResponse({"success": True, "message_id": message.pk})


@require_http_methods(["POST"])
def feedback_message_update(request: HttpRequest) -> JsonResponse:
    """Обновить сообщение пользователя/гостя в виджете поддержки.

    Args:
        request (HttpRequest): HTTP-запрос с JSON payload (message_id, text).

    Returns:
        JsonResponse: Результат обновления сообщения.
    """
    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        payload = request.POST

    message_id = int(payload.get("message_id") or 0)
    new_text = str(payload.get("text") or "").strip()
    if not message_id or not new_text:
        return JsonResponse({"success": False, "error": "Неверные данные."}, status=400)

    message = (
        SupportMessage.objects.select_related("thread").filter(pk=message_id).first()
    )
    if message is None:
        return JsonResponse(
            {"success": False, "error": "Сообщение не найдено."},
            status=404,
        )
    if message.is_from_admin:
        return JsonResponse(
            {"success": False, "error": "Редактировать можно только свои сообщения."},
            status=403,
        )

    if request.user.is_authenticated:
        if message.user_id != request.user.id:
            return JsonResponse({"success": False, "error": "forbidden"}, status=403)
    else:
        thread_id = request.session.get("feedback_thread_id")
        if not thread_id or message.thread_id != thread_id:
            return JsonResponse({"success": False, "error": "forbidden"}, status=403)

    if not can_edit_support_message(message):
        return JsonResponse(
            {
                "success": False,
                "error": "Сообщение можно редактировать только в течение 15 минут после отправки.",
            },
            status=400,
        )

    updated_message = update_support_message_text(message=message, text=new_text)
    return JsonResponse(
        {
            "success": True,
            "message_id": updated_message.pk,
            "edited_at": (
                updated_message.edited_at.isoformat()
                if updated_message.edited_at
                else None
            ),
        }
    )


@login_required
@require_http_methods(["POST"])
def support_admin_update_message(request: HttpRequest) -> JsonResponse:
    """Обновить сообщение администратора в диалоге поддержки.

    Args:
        request (HttpRequest): HTTP-запрос с JSON payload (message_id, text).

    Returns:
        JsonResponse: Результат обновления сообщения.
    """
    if not (request.user.is_staff or request.user.is_superuser):
        return JsonResponse({"success": False, "error": "forbidden"}, status=403)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        payload = request.POST

    message_id = int(payload.get("message_id") or 0)
    new_text = str(payload.get("text") or "").strip()
    if not message_id or not new_text:
        return JsonResponse({"success": False, "error": "Неверные данные."}, status=400)

    message = SupportMessage.objects.filter(pk=message_id).first()
    if message is None:
        return JsonResponse(
            {"success": False, "error": "Сообщение не найдено."},
            status=404,
        )
    if not message.is_from_admin:
        return JsonResponse(
            {
                "success": False,
                "error": "Можно редактировать только сообщения администратора.",
            },
            status=403,
        )
    if not can_edit_support_message(message):
        return JsonResponse(
            {
                "success": False,
                "error": "Сообщение можно редактировать только в течение 15 минут после отправки.",
            },
            status=400,
        )

    updated_message = update_support_message_text(message=message, text=new_text)
    return JsonResponse(
        {
            "success": True,
            "message_id": updated_message.pk,
            "edited_at": (
                updated_message.edited_at.isoformat()
                if updated_message.edited_at
                else None
            ),
        }
    )


@login_required
@require_http_methods(["POST"])
def support_admin_delete_message(request: HttpRequest) -> JsonResponse:
    """Удалить сообщение администратора в диалоге поддержки.

    Args:
        request (HttpRequest): HTTP-запрос с JSON payload (message_id).

    Returns:
        JsonResponse: Результат удаления сообщения.
    """
    if not (request.user.is_staff or request.user.is_superuser):
        return JsonResponse({"success": False, "error": "forbidden"}, status=403)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        payload = request.POST

    message_id = int(payload.get("message_id") or 0)
    if not message_id:
        return JsonResponse({"success": False, "error": "Неверные данные."}, status=400)

    message = (
        SupportMessage.objects.select_related("thread").filter(pk=message_id).first()
    )
    if message is None:
        return JsonResponse(
            {"success": False, "error": "Сообщение не найдено."},
            status=404,
        )
    if not message.is_from_admin:
        return JsonResponse(
            {
                "success": False,
                "error": "Можно удалять только сообщения администратора.",
            },
            status=403,
        )
    if not can_delete_support_message(message):
        return JsonResponse(
            {
                "success": False,
                "error": "Сообщение нельзя удалить.",
            },
            status=400,
        )

    delete_support_message(message=message)
    return JsonResponse({"success": True, "message_id": message_id})


@login_required
@require_safe
def support_admin_unread_count(request: HttpRequest) -> JsonResponse:
    """Вернуть число непрочитанных сообщений для админского интерфейса."""
    if not (request.user.is_staff or request.user.is_superuser):
        return JsonResponse({"count": 0})
    return JsonResponse({"count": get_unread_count_for_admin()})


@require_safe
def private_chat_access(request):
    """
    Обработка ссылки на закрытый канал @TennisFanru.
    Проверяет подписку пользователя и либо создаёт одноразовую ссылку,
    либо показывает сообщение о необходимости приобрести подписку.
    """
    if not request.user.is_authenticated:
        return render(
            request,
            "core/private_chat_access.html",
            {
                "has_access": False,
                "reason": "Необходимо войти в аккаунт.",
                "is_authenticated": False,
            },
            status=403,
        )

    from apps.telegram_bot import services as bot_services
    from apps.telegram_bot.private_chat import get_private_chat_access_status

    has_access, reason = get_private_chat_access_status(request.user)

    if not has_access:
        return render(
            request,
            "core/private_chat_access.html",
            {
                "has_access": False,
                "reason": reason,
                "is_authenticated": True,
            },
            status=403,
        )

    # Создаём одноразовую ссылку на канал
    logger.info(
        "private_chat_access: creating invite link for user_id=%s, username=%s",
        request.user.id,
        request.user.username,
    )
    invite_link = bot_services.create_private_chat_invite_link(
        expire_seconds=1800, member_limit=1
    )

    if not invite_link:
        logger.error(
            "private_chat_access: failed to create invite link for user_id=%s",
            request.user.id,
        )
        return render(
            request,
            "core/private_chat_access.html",
            {
                "has_access": True,
                "error": "Не удалось создать ссылку для входа. Возможно, бот не имеет необходимых прав администратора канала. Обратитесь в поддержку.",
                "is_authenticated": True,
            },
            status=500,
        )

    logger.info(
        "private_chat_access: successfully created invite link for user_id=%s",
        request.user.id,
    )

    # Редиректим на одноразовую ссылку
    return redirect(invite_link)
