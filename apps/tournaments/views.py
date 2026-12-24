"""
Tournaments views.
"""

import json
import logging
from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime, time
from decimal import Decimal
from functools import wraps
from itertools import groupby
from typing import Any, cast
from urllib.parse import quote, urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import AbstractBaseUser, AnonymousUser
from django.core.paginator import Paginator
from django.db import models, transaction
from django.db.models import Count, Prefetch, Q, prefetch_related_objects
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST, require_safe
from loguru import logger as log

from apps.clubs.models import (
    ClubJoinRequest,
    ClubJoinRequestStatus,
    ClubMember,
    ClubMembershipFee,
    ClubMemberStatus,
)
from apps.clubs.plan_services import (
    RegistrationMode,
    can_member_register_for_tournament,
)
from apps.clubs.plan_services import (
    check_tournament_registration_eligibility as check_club_tournament_registration_eligibility,
)
from apps.clubs.services import get_fee_status_for_member, user_can_manage_club
from apps.core.decorators import require_filled_profile
from apps.core.geo import region_to_slug, should_show_moscow_geo_fields
from apps.core.home_city_counters import (
    ACTIVE_TOURNAMENT_STATUSES,
    NEW_FILTER_PARAM,
    TOURNAMENTS_SEEN_COOKIE,
    is_new_filter_enabled,
    is_new_item,
    mark_list_seen,
    new_items_cutoff,
)
from apps.core.metrika import (
    TOURNAMENT_PAYMENT_STARTED,
    TOURNAMENT_REGISTRATION_SUCCESS,
    queue_metrika_goal,
    tournament_goal_params,
)
from apps.core.text_search import filter_field_contains_ci
from apps.notifications.services import create_notification
from apps.tournaments.local_feed import (
    get_player_participating_tournament_ids,
    rank_tournaments_near_player,
)
from apps.users.models import Player, SkillLevel, User

from .cancel import (
    TournamentLifecycleError,
    cancel_tournament,
    extend_registration,
    reopen_tournament,
)
from .entry_payment import (
    RegistrationPaymentError,
    RegistrationPaymentMethod,
    apply_registration_payment,
    cancel_pending_entry_invoice,
    close_expected_onsite_payments,
    confirm_onsite_payment,
    create_entry_refund_request,
    get_registration_closed_reason,
    get_registration_payment_options,
    get_tournament_entry_amount,
    has_onsite_payment,
    has_received_entry_payment,
    lock_registration_payment_users,
    receive_postpayment_on_court,
    resolve_registration_payment_method,
    switch_postpayment_to_onsite,
    user_is_registered,
)
from .fan import _is_fan
from .fan import generate_bracket as fan_generate_bracket
from .forms import TournamentPhotoUploadForm, TournamentRegistrationWindowForm
from .landing import (
    VARIANT_BY_VALUE,
    build_tournament_filter_chips,
    geo_area_choices,
    region_options,
    resolve_landing,
    variant_options,
)
from .manual_pairing import (
    ManualPairingError,
    ensure_round_robin_schedule,
    get_round_winners,
    load_entities,
    match_entity_token,
    maybe_autoadvance_manual,
    pairing_state,
    parse_pair_tokens,
    save_manual_round,
    start_manual_tournament,
    supports_manual_pairing,
    update_manual_pair,
)
from .map import build_tournaments_map
from .models import (
    Match,
    MatchResultProposal,
    PairingMode,
    SparringDeadlineExtension,
    Tournament,
    TournamentEntryPayment,
    TournamentEntryRefundRequest,
    TournamentFormat,
    TournamentOnsitePayment,
    TournamentPhoto,
    TournamentPlayerResult,
    TournamentPostpaymentInvoice,
    TournamentStatus,
    TournamentTeam,
    TournamentType,
)
from .olympic_consolation import _is_olympic
from .olympic_consolation import generate_bracket as olympic_generate_bracket
from .photo_services import (
    can_manage_all_tournament_winner_photos,
    can_participant_delete_photo,
    can_participant_upload_photo,
    can_toggle_tournament_photo_winner,
    dismiss_photo_upload_prompt,
    get_next_photo_order,
    get_participant_photo_count,
    is_active_tournament_participant,
    should_show_photo_upload_prompt,
)
from .platform_home import (
    CLUB_FILTER_CLUB_ONLY,
    CLUB_FILTER_PLATFORM,
    club_filter_choices_for_tournament_lists,
    order_tournaments_active_first,
    order_with_cancelled_last,
)
from .postpayment import (
    build_participant_payment_statuses,
    finalize_postpayment_window,
    format_postpayment_open_summary,
    get_pending_postpayment_invoices,
    get_pending_postpayment_users,
    get_postpayment_progress,
    is_postpayment_decision_required,
    notify_postpayment_switched_to_onsite,
    open_postpayment_window,
    tournament_allows_postpayment_registration,
)
from .proposal_service import (
    ProposalValidationError,
    resolve_result_proposal,
    submit_match_result,
)
from .retroactive import (
    RETROACTIVE_PAYMENT_CHOICES,
    RetroactivePaymentState,
    RetroactiveTournamentError,
    can_enable_retroactive_mode,
    enable_retroactive_mode,
    find_former_participants,
    get_participant_retroactive_payment_state,
    is_past_unstarted_tournament,
    set_retroactive_payment_status,
)
from .retroactive import (
    player_has_matches_in_tournament as _player_has_matches,
)
from .retroactive import (
    team_has_matches_in_tournament as _team_has_matches,
)
from .round_robin import (
    _is_round_robin,
    compute_standings,
    compute_standings_for_entities,
    get_match_matrix,
    get_match_matrix_for_entities,
    order_matrix_by_standings,
)
from .round_robin import (
    generate_bracket as round_robin_generate_bracket,
)
from .seo import build_tournament_sports_event_json
from .tables_stats import build_tables_dashboard
from .tvd import (
    TVD_STAGE_CONSOLATION_RR,
    TVD_STAGE_GROUP,
    TVD_STAGE_MAIN_RR,
    TVD_STAGE_MAIN_RR_1_3,
    TVD_STAGE_MAIN_RR_4_6,
    _is_tvd,
    get_tvd_rr_entities_and_matches,
)
from .tvd import (
    check_and_finalize as tvd_check_and_finalize,
)
from .tvd import (
    generate_consolation_bracket as tvd_generate_consolation_bracket,
)
from .tvd import (
    generate_groups as tvd_generate_groups,
)
from .tvd import (
    generate_main_bracket as tvd_generate_main_bracket,
)
from .tvd import (
    generate_playoffs as tvd_generate_playoffs,
)
from .tvd import (
    is_group_stage_complete as tvd_is_group_stage_complete,
)
from .utils import (
    attach_tournament_result_order_flags,
    find_blocking_earlier_tournament_match,
    format_tournament_match_order_block_message,
    generate_tournament_with_start_date,
    get_match_opponent_users,
    order_player_matches_for_display,
)

logger = logging.getLogger(__name__)

MATCH_FORMAT_DESCRIPTIONS = {
    "1_set_6": "1 сет до 6 геймов. Матч до 6 выигранных геймов (при счёте 6:6 — игра до 7).",
    "1_set_tiebreak": "1 сет с тай-брейком. Матч до 6 геймов, при 6:6 — тай-брейк до 7 очков.",
    "2_sets": (
        "2 сета до победы. Побеждает тот, кто выиграет 2 сета. "
        "При счёте 1:1 — третий сет (по договорённости игроков вместо сета можно сыграть тай-брейк)."
    ),
    "fast4": "2 коротких сета + супертай-брейк. Сеты до 4 геймов, при 1:1 — супертай-брейк до 10 очков.",
}


def _get_safe_next_url(request, fallback: str) -> str:
    next_url = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    return fallback


def login_required_with_message(
    message="Данная информация доступна только для зарегистрированных пользователей.",
):
    """
    Декоратор, требующий авторизации и показывающий сообщение при редиректе.
    """

    def decorator(view_func):
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            if not request.user.is_authenticated:
                messages.info(request, message)
                from django.conf import settings

                login_url = getattr(settings, "LOGIN_URL", "login")

                next_url = request.get_full_path()
                return redirect(f"{reverse(login_url)}?next={next_url}")
            return view_func(request, *args, **kwargs)

        return wrapper

    return decorator


def _get_club_panel_context_for_tournament(request, tournament):
    """Return club panel context for active club members viewing a club tournament."""
    if (
        tournament is None
        or not tournament.club_id
        or not request.user.is_authenticated
    ):
        return {}

    club = tournament.club
    is_member = ClubMember.objects.filter(
        club=club,
        user=request.user,
        status=ClubMemberStatus.ACTIVE,
    ).exists()
    if not is_member:
        return {}

    return {"is_club_panel": True, "club": club}


def _match_participants(match):
    """
    Возвращает множество игроков — участников матча.
    Для одиночных: player1, player2. Для парных: все четверо из team1 и team2.
    """
    participants = set()
    if match.team1 and match.team2:
        for team in (match.team1, match.team2):
            if team.player1_id:
                participants.add(team.player1)
            if team.player2_id:
                participants.add(team.player2)
    else:
        if match.player1_id:
            participants.add(match.player1)
        if match.player2_id:
            participants.add(match.player2)
    return participants


def _build_bracket_standings(tournament, is_fan, is_olympic):
    """
    Построить турнирную таблицу для страницы турнира (FAN или Олимпийская система).
    Возвращает список словарей с ключами place, player, team, fan_points, round_eliminated или None.
    """
    if not (is_fan or is_olympic):
        return None
    if is_olympic:
        results_by_place = list(
            tournament.fan_results.filter(place__isnull=False)
            .select_related("player__user")
            .order_by("place")
        )
        if not results_by_place:
            return None
        if tournament.is_doubles():
            seen_places = set()
            standings = []
            for r in results_by_place:
                if r.place in seen_places:
                    continue
                seen_places.add(r.place)
                team = (
                    tournament.teams.filter(
                        Q(player1=r.player) | Q(player2=r.player), player2__isnull=False
                    )
                    .select_related("player1__user", "player2__user")
                    .first()
                )
                standings.append(
                    {
                        "place": r.place,
                        "player": team.player1 if team else r.player,
                        "team": team,
                        "fan_points": r.fan_points,
                        "round_eliminated": f"Место {r.place}",
                    }
                )
        else:
            standings = [
                {
                    "place": r.place,
                    "player": r.player,
                    "team": None,
                    "fan_points": r.fan_points,
                    "round_eliminated": f"Место {r.place}",
                }
                for r in results_by_place
            ]
        return standings
    # FAN
    fan_results: dict[int, TournamentPlayerResult] = {
        result.player_id: result for result in tournament.fan_results.all()
    }
    final_places: dict[int, int | None] = {}
    if tournament.status == TournamentStatus.COMPLETED:
        places_by_round: dict[str, int] = {
            TournamentPlayerResult.RoundEliminated.WINNER: 1,
            TournamentPlayerResult.RoundEliminated.FINAL: 2,
        }
        final_places = {
            player_id: result.place or places_by_round.get(result.round_eliminated)
            for player_id, result in fan_results.items()
        }
        if 1 not in final_places.values():
            final_places.clear()

    def standing_order(player: Player) -> tuple[bool, int, int, float]:
        """Сортировать по результату финала, сезонным очкам и рейтингу."""
        result = fan_results.get(player.pk)
        place = final_places.get(player.pk)
        points = result.fan_points if result else 0
        return (place is None, place or 0, -points, -player.total_points)

    if tournament.is_doubles():
        teams = list(
            tournament.teams.filter(player2__isnull=False).select_related(
                "player1__user", "player2__user"
            )
        )
        teams_sorted = sorted(teams, key=lambda team: standing_order(team.player1))
        standings = []
        for team in teams_sorted:
            fr = fan_results.get(team.player1_id)
            standings.append(
                {
                    "place": final_places.get(team.player1_id),
                    "player": team.player1,
                    "team": team,
                    "fan_points": fr.fan_points if fr else 0,
                    "round_eliminated": (
                        fr.get_round_eliminated_display() if fr else "—"
                    ),
                }
            )
    else:
        participants = list(
            tournament.participants.select_related("user").order_by("-total_points")
        )
        participants_sorted = sorted(participants, key=standing_order)
        standings = []
        for p in participants_sorted:
            fr = fan_results.get(p.id)
            standings.append(
                {
                    "place": final_places.get(p.id),
                    "player": p,
                    "team": None,
                    "fan_points": fr.fan_points if fr else 0,
                    "round_eliminated": (
                        fr.get_round_eliminated_display() if fr else "—"
                    ),
                }
            )
    return standings


def tournament_list(
    request,
    *,
    archive: bool = False,
    region_slug: str | None = None,
    area_slug: str | None = None,
    variant_slug: str | None = None,
):
    """Список турниров платформы и клубов.

    Завершённые идут после набора и «в игре», но перед отменёнными;
    позже завершённые выше. Архив по-прежнему показывает только завершённые.

    Регион, район/город и формат приходят либо из адреса (посадочные страницы для
    рекламы), либо из query-параметров (переключение фильтров на странице).
    Значение из адреса приоритетнее, а канонический адрес всегда указывает на
    ЧПУ-версию, чтобы query-версия не плодила дубли в индексе.

    Args:
        request (HttpRequest): HTTP-запрос со query-параметрами фильтров.
        archive (bool): Если True — показывать только завершённые турниры.
        region_slug (str | None): Слаг региона из адреса страницы.
        area_slug (str | None): Слаг района Москвы или города области из адреса.
        variant_slug (str | None): ``singles`` или ``doubles`` из адреса.

    Returns:
        HttpResponse: Страница списка или архива турниров.
    """
    landing_region = region_slug or (request.GET.get("region") or "").strip()
    landing_area = area_slug or (request.GET.get("area") or "").strip()
    landing_variant = variant_slug or (request.GET.get("variant") or "").strip()
    city = (request.GET.get("city") or "").strip()
    path_locks_geo = bool(region_slug or area_slug)
    show_moscow_geo_filters = path_locks_geo or should_show_moscow_geo_fields(city)
    if not show_moscow_geo_filters:
        landing_region = ""
        landing_area = ""
    landing = resolve_landing(landing_region, landing_area, landing_variant)
    category = request.GET.get("category", "")
    status: str
    if archive:
        status = str(TournamentStatus.COMPLETED)
    else:
        status = request.GET.get("status") or ""
    new_only = (not archive) and is_new_filter_enabled(
        request.GET.get(NEW_FILTER_PARAM)
    )
    club_filter = (request.GET.get("club") or "").strip()
    from apps.core.sports import Sport, parse_sport_filter

    sport_filter = parse_sport_filter(
        request.GET.get("sport"),
        default="all" if new_only else "tennis",
    )
    now = timezone.now()
    new_cutoff = new_items_cutoff(now=now)

    # Турниры платформы и клубов (клубные — с отдельным CTA «Вступить в клуб»).
    tournaments = (
        Tournament.objects.all()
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

    if landing.region:
        tournaments = tournaments.filter(region=landing.region)
    if landing.area is not None:
        tournaments = tournaments.filter(geo_area=landing.area)
    if landing.variant:
        tournaments = tournaments.filter(variant=landing.variant)
    if city:
        tournaments = filter_field_contains_ci(
            tournaments, "city", city, annotation="_tlist_city_l"
        )
    if category:
        tournaments = tournaments.filter(
            allowed_categories__category=category
        ).distinct()
    if status:
        tournaments = tournaments.filter(status=status)
    elif new_only:
        tournaments = tournaments.filter(status__in=ACTIVE_TOURNAMENT_STATUSES)
    if new_only:
        tournaments = tournaments.filter(created_at__gte=new_cutoff)
    if sport_filter != "all":
        tournaments = tournaments.filter(sport=sport_filter)
    if club_filter == CLUB_FILTER_PLATFORM:
        tournaments = tournaments.filter(club__isnull=True)
    elif club_filter == CLUB_FILTER_CLUB_ONLY:
        tournaments = tournaments.filter(club__isnull=False)
    elif club_filter:
        tournaments = tournaments.filter(club__slug=club_filter)

    tournaments = order_tournaments_active_first(tournaments)

    current_player = None
    pending_join_club_ids: set[int] = set()
    member_club_ids: set[int] = set()
    if request.user.is_authenticated:
        current_player = getattr(request.user, "player", None)
        if current_player is None:
            current_player = Player.objects.filter(user=request.user).first()
        pending_join_club_ids = set(
            ClubJoinRequest.objects.filter(
                user=request.user,
                status=ClubJoinRequestStatus.PENDING,
            ).values_list("club_id", flat=True)
        )
        member_club_ids = set(
            ClubMember.objects.filter(
                user=request.user,
                status=ClubMemberStatus.ACTIVE,
            ).values_list("club_id", flat=True)
        )

    viewer_city = (getattr(current_player, "city", "") or "").strip()
    participating_ids = (
        get_player_participating_tournament_ids(current_player)
        if not archive
        else set()
    )
    group_by_proximity = bool(viewer_city) and not archive
    use_ranked_feed = (group_by_proximity or bool(participating_ids)) and not archive
    ordered_tournaments = (
        rank_tournaments_near_player(
            tournaments.prefetch_related(None),
            viewer_city=viewer_city,
            participating_ids=participating_ids,
        )
        if use_ranked_feed
        else tournaments
    )
    has_participating_in_feed = (
        any(getattr(item, "is_participating", False) for item in ordered_tournaments)
        if isinstance(ordered_tournaments, list)
        else False
    )
    has_local_in_feed = (
        any(
            getattr(item, "feed_section", "") == "local" for item in ordered_tournaments
        )
        if isinstance(ordered_tournaments, list)
        else False
    )
    has_local_participating = (
        any(
            getattr(item, "is_participating", False)
            and getattr(item, "is_local", False)
            for item in ordered_tournaments
        )
        if isinstance(ordered_tournaments, list)
        else False
    )
    has_feed_sections = group_by_proximity or has_participating_in_feed

    paginator = Paginator(ordered_tournaments, 20)
    page_number = request.GET.get("page")
    tournaments_page = paginator.get_page(page_number)
    tournaments_page_list = list(tournaments_page.object_list)
    if use_ranked_feed:
        prefetch_related_objects(
            tournaments_page_list,
            "participants__user",
            "allowed_categories",
            "teams__player1__user",
            "teams__player2__user",
        )

    region_opts = region_options()
    variant_opts = variant_options()
    club_choices = list(club_filter_choices_for_tournament_lists())
    current_region = region_to_slug(landing.region)
    current_variant = VARIANT_BY_VALUE.get(landing.variant, "")
    filter_chips = build_tournament_filter_chips(
        current_region=current_region,
        region_opts=region_opts,
        current_area_name=landing.area.name if landing.area else "",
        current_variant=current_variant,
        variant_opts=variant_opts,
        current_city=city,
        current_category=category,
        category_choices=SkillLevel.choices,
        current_status=status,
        is_archive=archive,
        club_filter=club_filter,
        club_choices=club_choices,
        is_new_only=new_only,
    )

    from apps.tournaments.platform_home import get_tournament_public_status_label

    for tournament in tournaments_page_list:
        tournament.is_participating = tournament.pk in participating_ids
        tournament.is_new = bool(
            not archive
            and tournament.status in ACTIVE_TOURNAMENT_STATUSES
            and is_new_item(tournament.created_at, now=now)
        )
        tournament.card_action_label = "Записаться"
        tournament.card_action_url = None
        tournament.card_action_is_primary = False
        tournament.card_action_disabled = True
        tournament.card_action_is_join_form = False
        tournament.card_join_club_slug = ""
        tournament.card_join_next_url = ""
        if tournament.is_doubles():
            current_slots_count = int(
                getattr(tournament, "full_teams_count_annotated", 0)
            )
            max_slots = tournament.max_teams
        else:
            current_slots_count = int(getattr(tournament, "participants_count", 0))
            max_slots = tournament.max_participants
        tournament.current_slots_count = current_slots_count
        tournament.is_full_annotated = bool(
            max_slots and current_slots_count >= max_slots
        )
        tournament.card_status_label = get_tournament_public_status_label(tournament)

        if tournament.status == TournamentStatus.COMPLETED:
            tournament.card_action_label = "Турнир завершён"
            continue
        if tournament.status == TournamentStatus.CANCELLED:
            tournament.card_action_label = "Турнир отменён"
            continue
        if tournament.is_participating:
            tournament.card_action_label = (
                "Вы записаны"
                if tournament.status == TournamentStatus.UPCOMING
                else "Вы участвуете"
            )
            continue
        if tournament.status != TournamentStatus.UPCOMING:
            tournament.card_action_label = "Регистрация закрыта"
            continue
        if tournament.bracket_generated or tournament.postpayment_window_started_at:
            tournament.card_action_label = "Регистрация закрыта"
            continue
        if tournament.is_full_annotated:
            tournament.card_action_label = "Мест нет"
            continue

        if not request.user.is_authenticated:
            # Аноним идёт сразу на регистрацию: @login_required отправит его на вход
            # с next на этот турнир, поэтому после авторизации он вернётся к
            # выбранному турниру, а не в общий каталог.
            tournament.card_action_label = "Принять участие"
            tournament.card_action_url = reverse(
                (
                    "tournament_register_doubles"
                    if tournament.is_doubles()
                    else "tournament_register"
                ),
                kwargs={"slug": tournament.slug},
            )
            tournament.card_action_is_primary = True
            tournament.card_action_disabled = False
            continue

        if current_player is None:
            tournament.card_action_label = "Недоступно"
            continue

        if tournament.is_doubles():
            user_is_registered = _is_player_registered_in_doubles(
                tournament, current_player
            )
            register_url = reverse(
                "tournament_register_doubles",
                kwargs={"slug": tournament.slug},
            )
        else:
            user_is_registered = tournament.participants.filter(
                id=current_player.id
            ).exists()
            register_url = reverse(
                "tournament_register",
                kwargs={"slug": tournament.slug},
            )

        if user_is_registered:
            tournament.card_action_label = "Вы записаны"
            continue

        if (
            tournament.club_id
            and not tournament.is_open_interclub
            and tournament.club_id not in member_club_ids
        ):
            tournament.card_join_next_url = reverse(
                "tournament_detail",
                kwargs={"slug": tournament.slug},
            )
            tournament.card_join_club_slug = tournament.club.slug
            if tournament.club_id in pending_join_club_ids:
                tournament.card_action_label = "Заявка на вступление отправлена"
                tournament.card_action_disabled = True
            else:
                tournament.card_action_label = "Вступить в клуб"
                tournament.card_action_is_primary = True
                tournament.card_action_disabled = False
                tournament.card_action_is_join_form = True
            continue

        can_register, club_plan_error = True, ""
        tournament_member = _get_tournament_club_member(request.user, tournament)
        if tournament_member:
            can_register, club_plan_error = can_member_register_for_tournament(
                tournament_member,
                tournament,
            )
        elif current_player:
            can_register, error_message = _check_tournament_registration_eligibility(
                request,
                tournament,
                current_player,
            )
            club_plan_error = error_message or ""

        if not can_register:
            from apps.core.redirects import append_next
            from apps.users.sport_rating import PADEL_ENTRY_REQUIRED_MSG

            if club_plan_error == PADEL_ENTRY_REQUIRED_MSG:
                tournament.card_action_label = "Указать уровень"
                tournament.card_action_url = append_next(
                    reverse("padel_strength"),
                    register_url,
                )
                tournament.card_action_is_primary = True
                tournament.card_action_disabled = False
                continue
            tournament.card_action_label = "Недоступно"
            tournament.card_action_reason = club_plan_error
            continue

        tournament.card_action_label = "Записаться"
        tournament.card_action_url = register_url
        tournament.card_action_is_primary = True
        tournament.card_action_disabled = False

    map_query = [("sport", sport_filter)]
    if status:
        map_query.append(("status", status))
    if category:
        map_query.append(("category", category))
    if current_region:
        map_query.append(("region", current_region))
    if landing.area:
        map_query.append(("area", landing.area.slug))
    if landing.variant:
        map_query.append(("variant", landing.variant))
    if city:
        map_query.append(("city", city))
    if club_filter:
        map_query.append(("club", club_filter))

    context = {
        "tournaments": tournaments_page_list,
        "tournaments_page": tournaments_page,
        "group_by_proximity": group_by_proximity,
        "has_feed_sections": has_feed_sections,
        "has_local_in_feed": has_local_in_feed,
        "has_local_participating": has_local_participating,
        "viewer_city": viewer_city,
        "current_city": city,
        "current_category": category,
        "current_status": status,
        "landing": landing,
        "landing_heading": landing.heading,
        "landing_meta_description": landing.meta_description,
        "canonical_url": request.build_absolute_uri(landing.url),
        "region_options": region_opts,
        "area_options": (geo_area_choices(landing.region) if landing.region else []),
        "show_moscow_geo_filters": show_moscow_geo_filters,
        "variant_options": variant_opts,
        "current_region": current_region,
        "current_area": landing.area.slug if landing.area else "",
        "current_variant": current_variant,
        # Не использовать ключ current_club — он зарезервирован под клуб из context processor (base.html).
        "list_club_filter": club_filter,
        "club_filter_choices": club_choices,
        "category_choices": SkillLevel.choices,
        "current_sport": sport_filter,
        "sport_choices": Sport.choices,
        "filter_chips": filter_chips,
        "is_archive": archive,
        "is_new_only": new_only,
        "all_tournaments_url": reverse("tournament_list"),
        "yandex_maps_api_key": getattr(settings, "YANDEX_MAPS_API_KEY", "") or "",
        "tournament_map_url": (f"{reverse('tournament_map')}?{urlencode(map_query)}"),
        "sparring_map_url": reverse("sparring_map"),
        "sparring_invite_map_url": reverse("sparring_invite_map"),
    }
    response = render(request, "tournaments/list.html", context)
    if not archive:
        mark_list_seen(response, TOURNAMENTS_SEEN_COOKIE, secure=request.is_secure())
    return response


def tournament_region_landing(
    request,
    region_slug: str,
    area_slug: str | None = None,
    variant_slug: str | None = None,
):
    """Посадочная страница турниров по региону, району/городу и формату.

    Адрес страницы подставляется в объявление, поэтому фильтры приходят из пути,
    а не из query-параметров.

    Args:
        request (HttpRequest): HTTP-запрос.
        region_slug (str): Слаг региона: ``moscow`` или ``moskovskaya-oblast``.
        area_slug (str | None): Слаг района Москвы либо города области.
        variant_slug (str | None): ``singles`` или ``doubles``.

    Returns:
        HttpResponse: Страница списка турниров, суженная до направления.
    """
    return tournament_list(
        request,
        region_slug=region_slug,
        area_slug=area_slug,
        variant_slug=variant_slug,
    )


def tournament_archive(request):
    """Архив завершённых турниров.

    Args:
        request (HttpRequest): HTTP-запрос со query-параметрами фильтров.

    Returns:
        HttpResponse: Страница архива завершённых турниров.
    """
    return tournament_list(request, archive=True)


@require_safe
def tournament_map(request: HttpRequest) -> JsonResponse:
    """Турниры по городам для интерактивной карты.

    Args:
        request (HttpRequest): Запрос с активными фильтрами каталога.

    Returns:
        JsonResponse: Города с координатами и всеми подходящими турнирами.
    """
    from apps.core.sports import parse_sport_filter

    return JsonResponse(
        build_tournaments_map(
            sport=parse_sport_filter(request.GET.get("sport")),
            city=(request.GET.get("city") or "").strip(),
            status=(request.GET.get("status") or "").strip(),
            category=request.GET.get("category", ""),
            region=(request.GET.get("region") or "").strip(),
            area=(request.GET.get("area") or "").strip(),
            variant=(request.GET.get("variant") or "").strip(),
            club=(request.GET.get("club") or "").strip(),
        ),
        safe=False,
    )


def _get_interclub_context(request, tournament):
    """Контекст межклубных заявок для страницы турнира."""
    if not tournament.is_open_interclub or not tournament.club_id:
        return {}

    from apps.clubs.models import (
        ClubMemberRole,
        ClubMemberStatus,
        ClubTournamentApplication,
    )

    ctx: dict = {"is_interclub": True}

    if not request.user.is_authenticated:
        return ctx

    admin_clubs = list(
        request.user.club_memberships.filter(
            role=ClubMemberRole.ADMIN,
            status=ClubMemberStatus.ACTIVE,
        )
        .exclude(club_id=tournament.club_id)
        .select_related("club")
    )
    if not admin_clubs:
        return ctx

    existing_apps = {
        a.applicant_club_id: a
        for a in ClubTournamentApplication.objects.filter(
            tournament=tournament,
            applicant_club_id__in=[m.club_id for m in admin_clubs],
        )
    }

    can_apply_clubs = []
    applied_clubs = []
    for m in admin_clubs:
        app = existing_apps.get(m.club_id)
        if app:
            applied_clubs.append({"club": m.club, "application": app})
        else:
            can_apply_clubs.append(m.club)

    ctx["interclub_can_apply_clubs"] = can_apply_clubs
    ctx["interclub_applied_clubs"] = applied_clubs
    return ctx


def tournament_detail(request, slug):
    """Tournament detail page.

    Внутриклубные турниры (клуб задан, не межклубные) доступны для просмотра всем;
    зарегистрироваться может только активный член клуба-организатора.
    """
    tournament = get_object_or_404(
        Tournament.objects.select_related("court", "club", "geo_area").prefetch_related(
            "matches__player1__user",
            "matches__player2__user",
            "matches__winner__user",
            "matches__team1__player1__user",
            "matches__team1__player2__user",
            "matches__team2__player1__user",
            "matches__team2__player2__user",
            "participants__user",
            "fan_results__player__user",
            "teams__player1__user",
            "teams__player2__user",
            "allowed_categories",
            "tvd_groups__members__player__user",
            "tvd_groups__matches__player1__user",
            "tvd_groups__matches__player2__user",
            "tvd_groups__matches__winner__user",
            "photos__uploaded_by",
        ),
        slug=slug,
    )

    # Внутриклубные турниры доступны для просмотра всем; регистрация — только членам
    # клуба (см. can_register и блок «Вступить в клуб» в шаблоне).
    is_fan = _is_fan(tournament)
    is_olympic = _is_olympic(tournament)
    is_round_robin = _is_round_robin(tournament)
    is_tvd = _is_tvd(tournament)

    if is_fan or is_olympic:
        matches = tournament.matches.order_by(
            "is_consolation", "round_index", "round_order"
        )

        def round_key(m):
            return (m.round_name, m.is_consolation)

        matches_by_round = []
        for k, group in groupby(matches, key=round_key):
            matches_by_round.append((k[0], k[1], list(group)))
        matrix_participants = None
        matrix_data = None
        matrix_rows = None
        rr_standings = None
        tvd_groups = None
        tvd_main_matches = None
        tvd_consolation_matches = None
        tvd_main_rounds = None
        tvd_consolation_rounds = None
        tvd_standings = None
        standings = _build_bracket_standings(tournament, is_fan, is_olympic)
    elif is_round_robin:
        matches = tournament.matches.filter(is_consolation=False).order_by(
            "round_index", "round_order"
        )
        matches_by_round = []
        for _, g in groupby(matches, key=lambda m: m.round_index):
            round_matches = list(g)
            if round_matches:
                matches_by_round.append(
                    (round_matches[0].round_name, False, round_matches)
                )
        matrix_participants, matrix_data = get_match_matrix(tournament)
        rr_standings = compute_standings(tournament)
        matrix_participants, matrix_data = order_matrix_by_standings(
            matrix_participants, matrix_data, rr_standings
        )
        if tournament.status == "completed":
            fan_results_map = {
                r.player_id: r.fan_points
                for r in tournament.fan_results.select_related("player")
            }
            for row in rr_standings:
                pid = row["team"].player1_id if row.get("team") else row["player"].id
                row["rating_points"] = fan_results_map.get(pid)
        else:
            for row in rr_standings:
                row["rating_points"] = None

        def entity_id(r):
            return (r["team"] or r["player"]).id

        standings_by_entity = {entity_id(row): row for row in rr_standings}
        matrix_rows = []
        for i, p in enumerate(matrix_participants):
            row_cells = matrix_data[i] if i < len(matrix_data) else []
            st = standings_by_entity.get(p.id, {})
            matrix_rows.append(
                {
                    "participant": p,
                    "cells": row_cells,
                    "place": st.get("place"),
                    "points": st.get("points"),
                }
            )
        standings = None
        tvd_groups = None
        tvd_main_matches = None
        tvd_consolation_matches = None
        tvd_main_rounds = None
        tvd_consolation_rounds = None
        tvd_standings = None
    elif is_tvd:
        matches = tournament.matches.order_by(
            "is_consolation", "round_index", "round_order"
        )
        matches_by_round = []
        for m in matches:
            key = (m.round_name, m.is_consolation)
            found = next((r for r in matches_by_round if (r[0], r[1]) == key), None)
            if found:
                found[2].append(m)
            else:
                matches_by_round.append((m.round_name, m.is_consolation, [m]))
        matrix_participants = None
        matrix_data = None
        matrix_rows = None
        rr_standings = None
        standings = None
        tvd_groups = list(
            tournament.tvd_groups.prefetch_related(
                "members__player__user",
                "members__team__player1__user",
                "members__team__player2__user",
                "matches__player1__user",
                "matches__player2__user",
                "matches__winner__user",
                "matches__team1__player1__user",
                "matches__team1__player2__user",
                "matches__team2__player1__user",
                "matches__team2__player2__user",
                "matches__winner_team__player1__user",
                "matches__winner_team__player2__user",
            ).order_by("order")
        )
        tvd_main_matches = list(
            tournament.matches.filter(
                is_consolation=False,
                tvd_stage__in=(
                    "main_qf",
                    "main_sf",
                    "main_final",
                    "third_place",
                    "main_round_robin",
                    "main_rr_1_3",
                    "main_rr_4_6",
                ),
            ).order_by("round_index", "round_order")
        )
        tvd_consolation_matches = list(
            tournament.matches.filter(
                is_consolation=True,
                tvd_stage__in=(
                    "consolation_sf",
                    "consolation_final",
                    "consolation_round_robin",
                ),
            ).order_by("round_index", "round_order")
        )
        tvd_main_rounds = _group_matches_by_round(tvd_main_matches)
        tvd_consolation_rounds = _group_matches_by_round(tvd_consolation_matches)
        tvd_standings = list(
            tournament.fan_results.filter(place__isnull=False)
            .select_related("player__user")
            .order_by("place")
        )
        tvd_main_rr_standings = None
        tvd_main_rr_matrix_rows = None
        tvd_main_rr_matrix_participants = None
        tvd_cons_rr_standings = None
        tvd_cons_rr_matrix_rows = None
        tvd_cons_rr_matrix_participants = None
        tvd_rr_1_3_standings = None
        tvd_rr_1_3_matrix_rows = None
        tvd_rr_1_3_matrix_participants = None
        tvd_rr_4_6_standings = None
        tvd_rr_4_6_matrix_rows = None
        tvd_rr_4_6_matrix_participants = None
        main_rr_entities, main_rr_matches = get_tvd_rr_entities_and_matches(
            tournament, TVD_STAGE_MAIN_RR
        )
        if main_rr_entities and main_rr_matches:
            tvd_main_rr_standings = compute_standings_for_entities(
                tournament, main_rr_entities, main_rr_matches
            )
            tvd_main_rr_matrix_participants, main_rr_matrix = (
                get_match_matrix_for_entities(
                    tournament, main_rr_entities, main_rr_matches
                )
            )
            tvd_main_rr_matrix_participants, main_rr_matrix = order_matrix_by_standings(
                tvd_main_rr_matrix_participants, main_rr_matrix, tvd_main_rr_standings
            )
            standings_by_entity = {
                (row["team"] or row["player"]).id: row for row in tvd_main_rr_standings
            }
            tvd_main_rr_matrix_rows = []
            for i, p in enumerate(tvd_main_rr_matrix_participants):
                row_cells = main_rr_matrix[i] if i < len(main_rr_matrix) else []
                st = standings_by_entity.get(p.id, {})
                tvd_main_rr_matrix_rows.append(
                    {
                        "participant": p,
                        "cells": row_cells,
                        "place": st.get("place"),
                        "points": st.get("points"),
                    }
                )
        cons_rr_entities, cons_rr_matches = get_tvd_rr_entities_and_matches(
            tournament, TVD_STAGE_CONSOLATION_RR
        )
        if cons_rr_entities and cons_rr_matches:
            tvd_cons_rr_standings = compute_standings_for_entities(
                tournament, cons_rr_entities, cons_rr_matches
            )
            tvd_cons_rr_matrix_participants, cons_rr_matrix = (
                get_match_matrix_for_entities(
                    tournament, cons_rr_entities, cons_rr_matches
                )
            )
            tvd_cons_rr_matrix_participants, cons_rr_matrix = order_matrix_by_standings(
                tvd_cons_rr_matrix_participants, cons_rr_matrix, tvd_cons_rr_standings
            )
            standings_by_entity = {
                (row["team"] or row["player"]).id: row for row in tvd_cons_rr_standings
            }
            tvd_cons_rr_matrix_rows = []
            for i, p in enumerate(tvd_cons_rr_matrix_participants):
                row_cells = cons_rr_matrix[i] if i < len(cons_rr_matrix) else []
                st = standings_by_entity.get(p.id, {})
                tvd_cons_rr_matrix_rows.append(
                    {
                        "participant": p,
                        "cells": row_cells,
                        "place": st.get("place"),
                        "points": st.get("points"),
                    }
                )
        tvd_rr_1_3_standings = None
        tvd_rr_1_3_matrix_rows = None
        tvd_rr_1_3_matrix_participants = None
        tvd_rr_4_6_standings = None
        tvd_rr_4_6_matrix_rows = None
        tvd_rr_4_6_matrix_participants = None
        rr_1_3_entities, rr_1_3_matches = get_tvd_rr_entities_and_matches(
            tournament, TVD_STAGE_MAIN_RR_1_3
        )
        if rr_1_3_entities and rr_1_3_matches:
            tvd_rr_1_3_standings = compute_standings_for_entities(
                tournament, rr_1_3_entities, rr_1_3_matches
            )
            tvd_rr_1_3_matrix_participants, rr_1_3_matrix = (
                get_match_matrix_for_entities(
                    tournament, rr_1_3_entities, rr_1_3_matches
                )
            )
            tvd_rr_1_3_matrix_participants, rr_1_3_matrix = order_matrix_by_standings(
                tvd_rr_1_3_matrix_participants, rr_1_3_matrix, tvd_rr_1_3_standings
            )
            st_by_entity = {
                (r["team"] or r["player"]).id: r for r in tvd_rr_1_3_standings
            }
            tvd_rr_1_3_matrix_rows = []
            for i, p in enumerate(tvd_rr_1_3_matrix_participants):
                cells = rr_1_3_matrix[i] if i < len(rr_1_3_matrix) else []
                st = st_by_entity.get(p.id, {})
                tvd_rr_1_3_matrix_rows.append(
                    {
                        "participant": p,
                        "cells": cells,
                        "place": st.get("place"),
                        "points": st.get("points"),
                    }
                )
        rr_4_6_entities, rr_4_6_matches = get_tvd_rr_entities_and_matches(
            tournament, TVD_STAGE_MAIN_RR_4_6
        )
        if rr_4_6_entities and rr_4_6_matches:
            tvd_rr_4_6_standings = compute_standings_for_entities(
                tournament, rr_4_6_entities, rr_4_6_matches
            )
            tvd_rr_4_6_matrix_participants, rr_4_6_matrix = (
                get_match_matrix_for_entities(
                    tournament, rr_4_6_entities, rr_4_6_matches
                )
            )
            tvd_rr_4_6_matrix_participants, rr_4_6_matrix = order_matrix_by_standings(
                tvd_rr_4_6_matrix_participants, rr_4_6_matrix, tvd_rr_4_6_standings
            )
            st_by_entity = {
                (r["team"] or r["player"]).id: r for r in tvd_rr_4_6_standings
            }
            tvd_rr_4_6_matrix_rows = []
            for i, p in enumerate(tvd_rr_4_6_matrix_participants):
                cells = rr_4_6_matrix[i] if i < len(rr_4_6_matrix) else []
                st = st_by_entity.get(p.id, {})
                tvd_rr_4_6_matrix_rows.append(
                    {
                        "participant": p,
                        "cells": cells,
                        "place": st.get("place"),
                        "points": st.get("points"),
                    }
                )
    else:
        matches_by_round = None
        matches = tournament.matches.all().order_by("-scheduled_datetime")
        matrix_participants = None
        matrix_data = None
        matrix_rows = None
        rr_standings = None
        standings = None
        tvd_groups = None
        tvd_main_matches = None
        tvd_consolation_matches = None
        tvd_main_rounds = None
        tvd_consolation_rounds = None
        tvd_standings = None
        tvd_main_rr_standings = None
        tvd_main_rr_matrix_rows = None
        tvd_main_rr_matrix_participants = None
        tvd_cons_rr_standings = None
        tvd_cons_rr_matrix_rows = None
        tvd_cons_rr_matrix_participants = None
        tvd_rr_1_3_standings = None
        tvd_rr_1_3_matrix_rows = None
        tvd_rr_1_3_matrix_participants = None
        tvd_rr_4_6_standings = None
        tvd_rr_4_6_matrix_rows = None
        tvd_rr_4_6_matrix_participants = None

    if tournament.is_doubles():
        _ensure_doubles_participants_have_teams(tournament)
        _remove_duplicate_doubles_teams(tournament)
        _remove_solo_teams_for_teamed_players(tournament)
        participants_qs = []
        for team in tournament.teams.select_related(
            "player1__user", "player2__user"
        ).order_by("created_at"):
            participants_qs.append(team)
        solo_teams = [t for t in participants_qs if not t.player2_id]

        # Для микст-турниров фильтруем команды по противоположному полу
        if tournament.is_mixed_doubles() and request.user.is_authenticated:
            current_player = getattr(request.user, "player", None)
            if current_player and current_player.gender:
                solo_teams = [
                    t
                    for t in solo_teams
                    if t.player1.gender and t.player1.gender != current_player.gender
                ]

        can_join_team = (
            request.user.is_authenticated
            and getattr(request.user, "player", None)
            and not _is_player_registered_in_doubles(tournament, request.user.player)
            and solo_teams
        )
    else:
        participants_qs = tournament.participants.all()
        solo_teams = []
        can_join_team = False
        if is_fan or is_olympic or is_tvd:
            from apps.users.sport_rating import order_by_sport_rating

            participants_qs = order_by_sport_rating(participants_qs, tournament.sport)
        else:
            participants_qs = participants_qs.order_by(
                "user__last_name", "user__first_name"
            )

    match_format_description = None
    if is_round_robin and tournament.match_format:
        match_format_description = MATCH_FORMAT_DESCRIPTIONS.get(
            tournament.match_format, tournament.get_match_format_display()
        )

    # Проверяем, может ли пользователь зарегистрироваться
    user_is_registered = False
    can_register = False
    club_plan_error = ""
    registration_closed = bool(
        tournament.bracket_generated
        or tournament.is_full()
        or tournament.postpayment_window_started_at
    )

    if request.user.is_authenticated:
        current_player = getattr(request.user, "player", None)
        if current_player:
            if tournament.is_doubles():
                user_is_registered = _is_player_registered_in_doubles(
                    tournament, current_player
                )
            else:
                user_is_registered = tournament.participants.filter(
                    id=current_player.id
                ).exists()

            # Может зарегистрироваться, если не зарегистрирован и регистрация открыта
            can_register = not user_is_registered and not registration_closed
            if can_register:
                tournament_member = _get_tournament_club_member(
                    request.user, tournament
                )
                if tournament.club_id and not tournament.is_open_interclub:
                    if not tournament_member:
                        can_register = False
                elif tournament_member:
                    can_register_by_plan, plan_error = (
                        can_member_register_for_tournament(
                            tournament_member,
                            tournament,
                        )
                    )
                    if not can_register_by_plan:
                        can_register = False
                        club_plan_error = plan_error

    show_club_join_cta = False
    show_club_join_pending = False
    if (
        request.user.is_authenticated
        and tournament.club_id
        and not tournament.is_open_interclub
        and tournament.status
        not in (TournamentStatus.COMPLETED, TournamentStatus.CANCELLED)
    ):
        is_host_member = ClubMember.objects.filter(
            club_id=tournament.club_id,
            user=request.user,
            status=ClubMemberStatus.ACTIVE,
        ).exists()
        if not is_host_member and not user_is_registered:
            show_club_join_pending = ClubJoinRequest.objects.filter(
                club_id=tournament.club_id,
                user=request.user,
                status=ClubJoinRequestStatus.PENDING,
            ).exists()
            show_club_join_cta = not show_club_join_pending

    interclub_ctx = _get_interclub_context(request, tournament)

    from .withdraw import get_withdrawn_player_ids, get_withdrawn_team_ids

    withdrawn_player_ids = get_withdrawn_player_ids(tournament)
    withdrawn_team_ids = get_withdrawn_team_ids(tournament)

    user_pending_postpayment_invoice: TournamentPostpaymentInvoice | None = None
    user_can_switch_postpayment_to_onsite = False
    user_postpayment_payment_url = ""
    if (
        request.user.is_authenticated
        and user_is_registered
        and tournament.allow_postpayment
        and not tournament.bracket_generated
        and tournament.status
        not in (TournamentStatus.CANCELLED, TournamentStatus.COMPLETED)
    ):
        user_obj = cast(User, request.user)
        user_settled = (
            has_received_entry_payment(tournament, user_obj)
            or tournament.registration_coverages.filter(user=user_obj).exists()
            or has_onsite_payment(tournament, user_obj)
        )
        if not user_settled:
            user_pending_postpayment_invoice = (
                tournament.postpayment_invoices.filter(
                    user=user_obj,
                    status=TournamentPostpaymentInvoice.Status.PENDING,
                )
                .order_by("-pk")
                .first()
            )
            if (
                user_pending_postpayment_invoice is not None
                and tournament.postpayment_window_started_at is not None
            ):
                user_postpayment_payment_url = (
                    f"{reverse('payment_preview')}"
                    f"?type=tournament&id={tournament.pk}"
                    f"&invoice={user_pending_postpayment_invoice.pk}"
                )
            if tournament.allow_onsite_payment and (
                user_pending_postpayment_invoice is not None
                or tournament.postpayment_window_started_at is None
            ):
                user_can_switch_postpayment_to_onsite = True

    context = {
        "tournament": tournament,
        "allowed_categories_sorted": sorted(
            list(tournament.allowed_categories.all()),
            key=lambda ac: (
                [
                    SkillLevel.NOVICE,
                    SkillLevel.AMATEUR,
                    SkillLevel.EXPERIENCED,
                    SkillLevel.ADVANCED,
                    SkillLevel.PROFESSIONAL,
                ].index(ac.category)
                if ac.category
                in [
                    SkillLevel.NOVICE,
                    SkillLevel.AMATEUR,
                    SkillLevel.EXPERIENCED,
                    SkillLevel.ADVANCED,
                    SkillLevel.PROFESSIONAL,
                ]
                else 999
            ),
        ),
        "matches": matches,
        "matches_by_round": matches_by_round,
        "matrix_participants": matrix_participants,
        "matrix_data": matrix_data,
        "matrix_rows": matrix_rows,
        "rr_standings": rr_standings,
        "standings": standings,
        "is_fan": is_fan,
        "is_olympic": is_olympic,
        "is_round_robin": is_round_robin,
        "is_tvd": is_tvd,
        "match_format_description": match_format_description,
        "participants": participants_qs,
        "solo_teams": solo_teams,
        "can_join_team": can_join_team,
        "user_is_registered": user_is_registered,
        "user_pending_postpayment_invoice": user_pending_postpayment_invoice,
        "user_postpayment_payment_url": user_postpayment_payment_url,
        "user_can_switch_postpayment_to_onsite": user_can_switch_postpayment_to_onsite,
        "can_register": can_register,
        "club_plan_error": club_plan_error,
        "registration_closed": registration_closed,
        "show_club_join_cta": show_club_join_cta,
        "show_club_join_pending": show_club_join_pending,
        "tournament_join_next": request.get_full_path(),
        **interclub_ctx,
        "tvd_groups": tvd_groups if is_tvd else None,
        "tvd_main_matches": tvd_main_matches if is_tvd else None,
        "tvd_consolation_matches": tvd_consolation_matches if is_tvd else None,
        "tvd_main_rounds": tvd_main_rounds if is_tvd else None,
        "tvd_consolation_rounds": tvd_consolation_rounds if is_tvd else None,
        "tvd_standings": tvd_standings if is_tvd else None,
        "tvd_main_rr_standings": tvd_main_rr_standings if is_tvd else None,
        "tvd_main_rr_matrix_rows": tvd_main_rr_matrix_rows if is_tvd else None,
        "tvd_main_rr_matrix_participants": (
            tvd_main_rr_matrix_participants if is_tvd else None
        ),
        "tvd_cons_rr_standings": tvd_cons_rr_standings if is_tvd else None,
        "tvd_cons_rr_matrix_rows": tvd_cons_rr_matrix_rows if is_tvd else None,
        "tvd_cons_rr_matrix_participants": (
            tvd_cons_rr_matrix_participants if is_tvd else None
        ),
        "tvd_rr_1_3_standings": tvd_rr_1_3_standings if is_tvd else None,
        "tvd_rr_1_3_matrix_rows": tvd_rr_1_3_matrix_rows if is_tvd else None,
        "tvd_rr_1_3_matrix_participants": (
            tvd_rr_1_3_matrix_participants if is_tvd else None
        ),
        "tvd_rr_4_6_standings": tvd_rr_4_6_standings if is_tvd else None,
        "tvd_rr_4_6_matrix_rows": tvd_rr_4_6_matrix_rows if is_tvd else None,
        "tvd_rr_4_6_matrix_participants": (
            tvd_rr_4_6_matrix_participants if is_tvd else None
        ),
        "can_manage_tournament": _can_manage_tournament(request, tournament),
        "withdrawn_player_ids": withdrawn_player_ids,
        "withdrawn_team_ids": withdrawn_team_ids,
        **_get_participant_photo_context(request, tournament),
    }
    from .manual_stages import has_manual_stages, stage_context
    from .retroactive import is_draft_retroactive_tournament

    if has_manual_stages(tournament) and (
        not is_draft_retroactive_tournament(tournament)
        or context["can_manage_tournament"]
    ):
        context.update(stage_context(tournament))
    context.update(_get_club_panel_context_for_tournament(request, tournament))
    from django.conf import settings as dj_settings

    site_base = getattr(dj_settings, "TELEGRAM_BOT_SITE_BASE_URL", "") or ""
    if not site_base:
        site_base = request.build_absolute_uri("/").rstrip("/")
    context["sports_event_json"] = build_tournament_sports_event_json(
        tournament,
        absolute_url=request.build_absolute_uri(
            reverse("tournament_detail", kwargs={"slug": tournament.slug})
        ),
        site_base_url=site_base.rstrip("/"),
    )
    if is_tvd:
        return render(request, "tournaments/tvd_detail.html", context)
    return render(request, "tournaments/detail.html", context)


def _group_matches_by_round(matches):
    """Сгруппировать матчи по турам с дедлайном тура.

    Args:
        matches: Итерируемая последовательность матчей (уже отсортированных).

    Returns:
        list[tuple[str, list, datetime | None]]: Кортежи
        ``(название тура, матчи тура, дедлайн тура)``. Дедлайн — первый
        непустой ``deadline`` среди матчей тура (у всех матчей тура он
        обычно одинаковый).
    """
    from collections import OrderedDict

    rounds: OrderedDict[str, list] = OrderedDict()
    for m in matches:
        key = m.round_name or m.tvd_stage
        rounds.setdefault(key, []).append(m)
    result: list[tuple[str, list, object]] = []
    for name, round_matches in rounds.items():
        deadline = next((m.deadline for m in round_matches if m.deadline), None)
        result.append((name, round_matches, deadline))
    return result


def _can_manage_tournament(request, tournament):
    """Доступ к странице и действиям управления турниром.

    Клубный турнир может управлять только admin/manager этого клуба — те же
    правила, что и для редактирования турнира в панели клуба. Права staff
    платформы без роли в клубе недостаточны (иначе расходится с
    ``clubs:tournament_edit`` и создаёт риск случайных действий).

    Турнир без клуба (платформа): только сотрудники (``is_staff``).

    Args:
        request: HTTP-запрос.
        tournament: Модель турнира.

    Returns:
        bool: True, если пользователь может управлять турниром.
    """
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return False
    if tournament.club_id:
        return user_can_manage_club(request.user, tournament.club)
    return bool(request.user.is_staff)


def _get_request_player(request):
    """Получить профиль игрока текущего пользователя."""
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return None
    return getattr(request.user, "player", None)


def _get_participant_photo_context(request, tournament):
    """Контекст загрузки фото для страницы турнира."""
    player = _get_request_player(request)
    count = 0
    can_upload_as_participant = False
    is_active_participant = False
    can_manage = _can_manage_tournament(request, tournament)
    if player:
        is_active_participant = is_active_tournament_participant(tournament, player)
        count = get_participant_photo_count(tournament, player)
        can_upload_as_participant = can_participant_upload_photo(tournament, player)

    limit = TournamentPhoto.PARTICIPANT_PHOTO_LIMIT
    limit_reached = is_active_participant and not can_manage and count >= limit
    return {
        "can_upload_tournament_photo": can_upload_as_participant or can_manage,
        "can_manage_tournament_photos": can_manage,
        "can_toggle_all_tournament_winner_photos": can_manage_all_tournament_winner_photos(
            request.user, tournament
        ),
        "show_tournament_photo_upload_ui": is_active_participant or can_manage,
        "participant_photo_count": count,
        "participant_photo_limit": limit,
        "participant_photo_limit_reached": limit_reached,
        "is_active_tournament_participant": is_active_participant,
        "current_player": player,
        **_get_photo_upload_prompt_context(request, tournament),
    }


def _get_photo_upload_prompt_context(request, tournament):
    """Контекст всплывающего напоминания загрузить фото с турнира."""
    player = _get_request_player(request)
    show = should_show_photo_upload_prompt(tournament, player)
    return {
        "show_photo_upload_prompt": show,
        "photo_prompt_tournament": tournament if show else None,
    }


@login_required
def tournament_photo_upload(request, slug):
    """Загрузка фото участником или управляющим турнира в галерею."""
    if request.method != "POST":
        return redirect("tournament_detail", slug=slug)

    player = _get_request_player(request)

    form = TournamentPhotoUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        return redirect("tournament_detail", slug=slug)

    with transaction.atomic():
        tournament = get_object_or_404(
            Tournament.objects.select_for_update(),
            slug=slug,
        )
        can_manage = _can_manage_tournament(request, tournament)
        is_participant = bool(
            player and is_active_tournament_participant(tournament, player)
        )

        if not can_manage and not is_participant:
            from django.http import HttpResponseForbidden

            return HttpResponseForbidden(
                "Загружать фото могут участники турнира или администраторы."
            )

        if not can_manage:
            if not player:
                from django.http import HttpResponseForbidden

                return HttpResponseForbidden("Профиль игрока не найден.")
            if not can_participant_upload_photo(tournament, player):
                messages.error(
                    request,
                    "Вы загрузили максимальное количество фото "
                    f"({TournamentPhoto.PARTICIPANT_PHOTO_LIMIT}).",
                )
                return redirect("tournament_detail", slug=slug)

        TournamentPhoto.objects.create(
            tournament=tournament,
            image=form.cleaned_data["image"],
            caption=form.cleaned_data.get("caption", ""),
            is_winner_photo=bool(form.cleaned_data.get("is_winner_photo")),
            order=get_next_photo_order(tournament),
            uploaded_by=player,
        )

    messages.success(request, "Фото добавлено в галерею турнира.")
    return redirect("tournament_detail", slug=slug)


@login_required
def tournament_photo_delete(request, slug, pk):
    """Удаление своего фото участником турнира."""
    if request.method != "POST":
        return redirect("tournament_detail", slug=slug)

    player = _get_request_player(request)
    if not player:
        from django.http import HttpResponseForbidden

        return HttpResponseForbidden("Профиль игрока не найден.")

    tournament = get_object_or_404(Tournament, slug=slug)
    photo = get_object_or_404(TournamentPhoto, pk=pk, tournament=tournament)

    if not can_participant_delete_photo(photo, player):
        from django.http import HttpResponseForbidden

        return HttpResponseForbidden("Можно удалять только свои фото.")

    photo.image.delete(save=False)
    photo.delete()
    messages.success(request, "Фото удалено.")
    return redirect("tournament_detail", slug=slug)


@login_required
def tournament_photo_prompt_dismiss(request, slug):
    """Отключить напоминание загрузить фото в галерею этого турнира."""
    if request.method != "POST":
        return redirect("tournament_detail", slug=slug)

    tournament = get_object_or_404(Tournament, slug=slug)
    player = _get_request_player(request)
    if not player or not is_active_tournament_participant(tournament, player):
        from django.http import HttpResponseForbidden

        return HttpResponseForbidden(
            "Отключить напоминание может только участник турнира."
        )

    dismiss_photo_upload_prompt(tournament, player)
    fallback = reverse("tournament_detail", kwargs={"slug": slug})
    return redirect(_get_safe_next_url(request, fallback))


@login_required
def tournament_photo_toggle_winner(request, slug: str, pk: int):
    """Переключить отметку «На фото победители» у фотографии турнира."""
    if request.method != "POST":
        return redirect("tournament_detail", slug=slug)

    tournament = get_object_or_404(Tournament.objects.select_related("club"), slug=slug)
    photo = get_object_or_404(TournamentPhoto, pk=pk, tournament=tournament)

    if not can_toggle_tournament_photo_winner(request.user, tournament, photo):
        from django.http import HttpResponseForbidden

        return HttpResponseForbidden(
            "Отмечать победные фото могут администраторы, организаторы турнира или автор снимка."
        )

    photo.is_winner_photo = not photo.is_winner_photo
    photo.save(update_fields=["is_winner_photo"])

    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        from django.http import JsonResponse

        return JsonResponse(
            {
                "ok": True,
                "photo_id": photo.pk,
                "is_winner_photo": photo.is_winner_photo,
            }
        )

    fallback = reverse("tournament_detail", kwargs={"slug": slug})
    return redirect(_get_safe_next_url(request, fallback))


def _tournament_manage_get_any_tournament(
    request: HttpRequest, slug: str
) -> Tournament | None:
    """Получить турнир и проверить право на общие действия управления.

    Args:
        request: Запрос организатора.
        slug: Публичный идентификатор турнира.

    Returns:
        Турнир при наличии прав, иначе None.

    Raises:
        Http404: Если турнир с указанным идентификатором не найден.
    """
    t: Tournament = get_object_or_404(Tournament, slug=slug)
    if not _can_manage_tournament(request, t):
        messages.error(request, "Нет доступа к управлению этим турниром.")
        return None
    return t


def _tournament_manual_generate(tournament: Tournament) -> tuple[bool, str, str]:
    """Ручной запуск турнира без ожидания дедлайна регистрации."""
    if tournament.uses_manual_pairing() and supports_manual_pairing(tournament):
        generate_fn, label = start_manual_tournament, "Перейти к парам"
    elif _is_tvd(tournament):
        generate_fn, label = tvd_generate_groups, "Сформировать группы"
    elif _is_fan(tournament):
        generate_fn, label = fan_generate_bracket, "Сформировать сетку"
    elif _is_olympic(tournament):
        generate_fn, label = olympic_generate_bracket, "Сформировать сетку"
    elif _is_round_robin(tournament):
        generate_fn, label = round_robin_generate_bracket, "Сформировать матчи"
    else:
        return False, "Неизвестный формат турнира.", "Запустить турнир"
    ok, message = generate_tournament_with_start_date(tournament, generate_fn)
    return ok, message, label


def _tournament_manage_primary_action(tournament: Tournament) -> tuple[bool, str]:
    """Главное ручное действие для формата турнира."""
    if tournament.status in (TournamentStatus.COMPLETED, TournamentStatus.CANCELLED):
        return False, ""
    if tournament.bracket_generated:
        return False, ""
    if supports_manual_pairing(tournament):
        return True, "Запустить турнир"
    if _is_round_robin(tournament):
        return True, "Сформировать матчи"
    if _is_fan(tournament) or _is_olympic(tournament):
        return True, "Сформировать сетку"
    return False, ""


def _insufficient_grace_deadline(tournament: Tournament):
    """Момент автоотмены после уведомления о недоборе (notified_at + 3ч).

    Args:
        tournament: Турнир.

    Returns:
        datetime | None: Дедлайн окна продления или None.
    """
    from datetime import timedelta

    notified = tournament.insufficient_participants_notified_at
    if (
        notified is None
        or tournament.bracket_generated
        or tournament.status != TournamentStatus.UPCOMING
    ):
        return None
    return notified + timedelta(hours=3)


@login_required
def tournament_manage(
    request: HttpRequest,
    slug: str,
    *,
    lifecycle_form: TournamentRegistrationWindowForm | None = None,
) -> HttpResponse:
    """Интерактивная страница управления турниром (staff или admin/manager клуба)."""
    tournament = get_object_or_404(
        Tournament.objects.prefetch_related(
            "participants__user",
            "teams__player1__user",
            "teams__player2__user",
            "matches__player1__user",
            "matches__player2__user",
            "matches__winner__user",
            "matches__team1__player1__user",
            "matches__team1__player2__user",
            "matches__team2__player1__user",
            "matches__team2__player2__user",
            "matches__winner_team__player1__user",
            "matches__winner_team__player2__user",
            "fan_results__player__user",
            "tvd_groups__members__player__user",
            "tvd_groups__members__team__player1__user",
            "tvd_groups__members__team__player2__user",
            "tvd_groups__matches__player1__user",
            "tvd_groups__matches__player2__user",
            "tvd_groups__matches__winner__user",
            "tvd_groups__matches__team1__player1__user",
            "tvd_groups__matches__team2__player1__user",
            "tvd_groups__matches__winner_team__player1__user",
        ),
        slug=slug,
    )
    if not _can_manage_tournament(request, tournament):
        from django.http import HttpResponseForbidden

        return HttpResponseForbidden("Нет доступа к управлению этим турниром.")

    from .manual_stages import has_manual_stages

    manual_stage_mode = has_manual_stages(tournament)
    is_tvd = _is_tvd(tournament)
    is_doubles = tournament.is_doubles()
    teams = []
    full_teams_count = 0
    players_for_pairs = []
    if is_doubles:
        _ensure_doubles_participants_have_teams(tournament)
        _remove_duplicate_doubles_teams(tournament)
        _remove_solo_teams_for_teamed_players(tournament)
        teams = list(
            tournament.teams.select_related("player1__user", "player2__user").order_by(
                "created_at"
            )
        )
        full_teams_count = sum(1 for t in teams if t.player2_id is not None)
        # Только игроки из одиночных заявок (ожидают партнёра); уже состоящие в паре не показываем
        solo_player_ids = {
            t.player1_id for t in teams if t.player1_id and t.player2_id is None
        }
        players_for_pairs = (
            list(
                Player.objects.filter(pk__in=solo_player_ids)
                .select_related("user")
                .order_by("user__last_name", "user__first_name")
            )
            if solo_player_ids
            else []
        )

    tvd_groups = (
        list(
            tournament.tvd_groups.prefetch_related(
                "members__player__user",
                "members__team__player1__user",
                "members__team__player2__user",
                Prefetch(
                    "matches",
                    queryset=Match.objects.select_related(
                        "player1__user",
                        "player2__user",
                        "winner__user",
                        "team1__player1__user",
                        "team1__player2__user",
                        "team2__player1__user",
                        "team2__player2__user",
                        "winner_team__player1__user",
                        "winner_team__player2__user",
                    ).order_by("round_order"),
                ),
            ).order_by("order")
        )
        if is_tvd
        else []
    )
    group_matches = [list(g.matches.all()) for g in tvd_groups]
    if is_tvd:
        tvd_main_matches = list(
            tournament.matches.filter(
                is_consolation=False,
                tvd_stage__in=(
                    "main_qf",
                    "main_sf",
                    "main_final",
                    "third_place",
                    "main_round_robin",
                    "main_rr_1_3",
                    "main_rr_4_6",
                ),
            ).order_by("round_index", "round_order")
        )
        tvd_consolation_matches = list(
            tournament.matches.filter(
                is_consolation=True,
                tvd_stage__in=(
                    "consolation_sf",
                    "consolation_final",
                    "consolation_round_robin",
                ),
            ).order_by("round_index", "round_order")
        )
    else:
        tvd_main_matches = list(
            tournament.matches.filter(is_consolation=False).order_by(
                "round_index", "round_order", "pk"
            )
        )
        tvd_consolation_matches = list(
            tournament.matches.filter(is_consolation=True).order_by(
                "round_index", "round_order", "pk"
            )
        )

    tvd_main_rounds = _group_matches_by_round(tvd_main_matches)
    tvd_consolation_rounds = _group_matches_by_round(tvd_consolation_matches)
    tvd_standings = list(
        tournament.fan_results.filter(place__isnull=False)
        .select_related("player__user")
        .order_by("place")
    )
    tvd_main_rr_standings = None
    tvd_main_rr_matrix_rows = None
    tvd_main_rr_matrix_participants = None
    tvd_cons_rr_standings = None
    tvd_cons_rr_matrix_rows = None
    tvd_cons_rr_matrix_participants = None
    main_rr_entities, main_rr_matches = get_tvd_rr_entities_and_matches(
        tournament, TVD_STAGE_MAIN_RR
    )
    if main_rr_entities and main_rr_matches:
        tvd_main_rr_standings = compute_standings_for_entities(
            tournament, main_rr_entities, main_rr_matches
        )
        tvd_main_rr_matrix_participants, main_rr_matrix = get_match_matrix_for_entities(
            tournament, main_rr_entities, main_rr_matches
        )
        tvd_main_rr_matrix_participants, main_rr_matrix = order_matrix_by_standings(
            tvd_main_rr_matrix_participants, main_rr_matrix, tvd_main_rr_standings
        )
        standings_by_entity = {
            (row["team"] or row["player"]).id: row for row in tvd_main_rr_standings
        }
        tvd_main_rr_matrix_rows = []
        for i, p in enumerate(tvd_main_rr_matrix_participants):
            row_cells = main_rr_matrix[i] if i < len(main_rr_matrix) else []
            st = standings_by_entity.get(p.id, {})
            tvd_main_rr_matrix_rows.append(
                {
                    "participant": p,
                    "cells": row_cells,
                    "place": st.get("place"),
                    "points": st.get("points"),
                }
            )
    cons_rr_entities, cons_rr_matches = get_tvd_rr_entities_and_matches(
        tournament, TVD_STAGE_CONSOLATION_RR
    )
    if cons_rr_entities and cons_rr_matches:
        tvd_cons_rr_standings = compute_standings_for_entities(
            tournament, cons_rr_entities, cons_rr_matches
        )
        tvd_cons_rr_matrix_participants, cons_rr_matrix = get_match_matrix_for_entities(
            tournament, cons_rr_entities, cons_rr_matches
        )
        tvd_cons_rr_matrix_participants, cons_rr_matrix = order_matrix_by_standings(
            tvd_cons_rr_matrix_participants, cons_rr_matrix, tvd_cons_rr_standings
        )
        standings_by_entity = {
            (row["team"] or row["player"]).id: row for row in tvd_cons_rr_standings
        }
        tvd_cons_rr_matrix_rows = []
        for i, p in enumerate(tvd_cons_rr_matrix_participants):
            row_cells = cons_rr_matrix[i] if i < len(cons_rr_matrix) else []
            st = standings_by_entity.get(p.id, {})
            tvd_cons_rr_matrix_rows.append(
                {
                    "participant": p,
                    "cells": row_cells,
                    "place": st.get("place"),
                    "points": st.get("points"),
                }
            )
    participants = list(
        tournament.participants.select_related("user").order_by(
            "user__last_name", "user__first_name"
        )
    )

    can_generate_groups = (
        is_tvd
        and not tournament.is_retroactive
        and tournament.status in (TournamentStatus.UPCOMING, TournamentStatus.ACTIVE)
        and not tvd_groups
        and (
            full_teams_count >= 4
            if is_doubles
            else tournament.participants.count() >= 4
        )
    )
    groups_complete = tvd_is_group_stage_complete(tournament) if tvd_groups else False
    can_generate_playoffs = (
        is_tvd
        and tournament.status == TournamentStatus.GROUP_STAGE
        and tvd_groups
        and groups_complete
    )
    playoff_matches = tournament.matches.filter(
        is_consolation=False,
        tvd_stage__in=(
            "main_qf",
            "main_sf",
            "main_final",
            "third_place",
            "main_round_robin",
            "main_rr_1_3",
            "main_rr_4_6",
        ),
    )
    all_playoff_done = (
        playoff_matches.exists()
        and not playoff_matches.filter(status=Match.MatchStatus.SCHEDULED).exists()
    )
    can_finalize = (
        is_tvd and tournament.status == TournamentStatus.PLAYOFFS and all_playoff_done
    )
    can_generate_primary_structure, generate_primary_structure_label = (
        _tournament_manage_primary_action(tournament)
    )

    players_available_to_add = list(
        _get_players_available_to_add_queryset(tournament)[:300]
    )

    from .withdraw import get_withdrawn_player_ids, get_withdrawn_team_ids

    withdrawn_player_ids = get_withdrawn_player_ids(tournament)
    withdrawn_team_ids = get_withdrawn_team_ids(tournament)
    can_withdraw_participants = (
        _is_round_robin(tournament)
        and tournament.bracket_generated
        and tournament.status
        not in (TournamentStatus.CANCELLED, TournamentStatus.COMPLETED)
    )

    context = {
        "tournament": tournament,
        "manual_stage_mode": manual_stage_mode,
        "is_doubles_tvd": is_doubles,
        "teams": teams,
        "full_teams_count": full_teams_count,
        "players_for_pairs": players_for_pairs,
        "tvd_groups": tvd_groups,
        "group_matches": group_matches,
        "tvd_main_matches": tvd_main_matches,
        "tvd_consolation_matches": tvd_consolation_matches,
        "tvd_main_rounds": tvd_main_rounds,
        "tvd_consolation_rounds": tvd_consolation_rounds,
        "tvd_standings": tvd_standings,
        "tvd_main_rr_standings": tvd_main_rr_standings,
        "tvd_main_rr_matrix_rows": tvd_main_rr_matrix_rows,
        "tvd_main_rr_matrix_participants": tvd_main_rr_matrix_participants,
        "tvd_cons_rr_standings": tvd_cons_rr_standings,
        "tvd_cons_rr_matrix_rows": tvd_cons_rr_matrix_rows,
        "tvd_cons_rr_matrix_participants": tvd_cons_rr_matrix_participants,
        "participants": participants,
        "is_tvd_manage": is_tvd,
        "can_generate_groups": can_generate_groups,
        "can_generate_playoffs": can_generate_playoffs,
        "can_finalize": can_finalize,
        "can_generate_primary_structure": can_generate_primary_structure,
        "generate_primary_structure_label": generate_primary_structure_label,
        "matches_section_title": "Плей-офф" if is_tvd else "Матчи турнира",
        "can_edit_tournament": bool(tournament.club_id),
        "can_cancel_tournament": tournament.status
        not in (TournamentStatus.CANCELLED, TournamentStatus.COMPLETED),
        "can_extend_registration": (
            tournament.status == TournamentStatus.UPCOMING
            and not tournament.bracket_generated
        ),
        "can_reopen_tournament": (
            tournament.status == TournamentStatus.CANCELLED
            and not tournament.bracket_generated
        ),
        "lifecycle_current_count": (
            tournament.full_teams_count()
            if tournament.is_doubles()
            else tournament.participants.count()
        ),
        "lifecycle_min_required": (
            tournament.min_teams
            if tournament.is_doubles()
            else tournament.min_participants
        ),
        "insufficient_grace_deadline": _insufficient_grace_deadline(tournament),
        "lifecycle_form": lifecycle_form
        or TournamentRegistrationWindowForm(
            tournament=tournament,
            reopening=tournament.status == TournamentStatus.CANCELLED,
            auto_id=(
                "reopen-%s"
                if tournament.status == TournamentStatus.CANCELLED
                else "extend-%s"
            ),
        ),
        "players_available_to_add": players_available_to_add,
        "withdrawn_player_ids": withdrawn_player_ids,
        "withdrawn_team_ids": withdrawn_team_ids,
        "can_withdraw_participants": can_withdraw_participants,
        "is_round_robin_manage": _is_round_robin(tournament),
        "supports_manual_pairing": supports_manual_pairing(tournament),
        "can_manage_manual_pairs": (
            supports_manual_pairing(tournament)
            and tournament.uses_manual_pairing()
            and tournament.manual_pairing_has_started()
            and tournament.status
            not in (TournamentStatus.COMPLETED, TournamentStatus.CANCELLED)
        ),
        "manual_pairs_have_matches": bool(tvd_main_matches),
        "next_url": "",
    }
    context["postpayment_progress"] = get_postpayment_progress(tournament)
    context["postpayment_invoices"] = list(
        get_pending_postpayment_invoices(tournament)
        .select_related("user")
        .order_by("due_at", "created_at")
    )
    context["onsite_payments"] = list(
        tournament.onsite_payments.select_related("user", "received_by")
    )
    payment_rows = (
        build_participant_payment_statuses(tournament)
        if tournament.entry_fee
        or context["onsite_payments"]
        or tournament.postpayment_window_started_at is not None
        or tournament.is_retroactive
        else []
    )
    if tournament.is_retroactive and payment_rows:
        from dataclasses import replace as _dc_replace

        payment_rows = [
            _dc_replace(
                row,
                retroactive_state=get_participant_retroactive_payment_state(
                    tournament, row.user_id
                ),
            )
            for row in payment_rows
        ]
    context["payment_rows"] = payment_rows
    context["retroactive_payment_choices"] = RETROACTIVE_PAYMENT_CHOICES
    context["retroactive_payment_states"] = (
        {row.user_id: row.retroactive_state for row in payment_rows}
        if tournament.is_retroactive
        else {}
    )
    from apps.tournaments.exports.bracket import BRACKET_EXPORT_TEMPLATES
    from apps.tournaments.manual_stages import has_manual_stages as _has_manual_stages

    context["can_enable_retroactive"] = can_enable_retroactive_mode(tournament)
    context["show_bracket_export_menu"] = bool(
        tournament.uses_manual_pairing() or tournament.is_retroactive
    )
    context["has_manual_stages_for_export"] = _has_manual_stages(tournament)
    context["bracket_export_templates"] = BRACKET_EXPORT_TEMPLATES
    context["is_past_unstarted"] = is_past_unstarted_tournament(tournament)
    context["can_edit_roster_retroactive"] = bool(
        tournament.is_retroactive
        and tournament.status
        not in (TournamentStatus.COMPLETED, TournamentStatus.CANCELLED)
    )
    context["former_participants"] = (
        find_former_participants(tournament)
        if tournament.is_retroactive
        and tournament.status
        not in (TournamentStatus.COMPLETED, TournamentStatus.CANCELLED)
        else []
    )
    context["locked_player_ids"] = (
        {p.pk for p in participants if _player_has_matches(tournament, p.pk)}
        if tournament.is_retroactive and not is_doubles
        else set()
    )
    context["locked_team_ids"] = (
        {t.pk for t in teams if _team_has_matches(tournament, t.pk)}
        if tournament.is_retroactive and is_doubles
        else set()
    )
    context["payment_summary"] = {
        "total": len(payment_rows),
        "success": sum(1 for row in payment_rows if row.status_tone == "success"),
        "warning": sum(1 for row in payment_rows if row.status_tone == "warning"),
        "danger": sum(1 for row in payment_rows if row.status_tone == "danger"),
        "neutral": sum(1 for row in payment_rows if row.status_tone == "neutral"),
    }
    postpayment_decision_required = is_postpayment_decision_required(tournament)
    unpaid_decision_rows = [
        row
        for row in payment_rows
        if row.pending_invoice_id is not None or row.status_tone == "danger"
    ]
    onsite_expected_count = sum(
        1 for row in payment_rows if row.expected_onsite_id is not None
    )
    current_fill = tournament.get_current_fill_count()
    min_fill_required = tournament.get_min_fill_required()
    context["postpayment_decision_required"] = postpayment_decision_required
    context["postpayment_decision_summary"] = {
        "paid_count": context["payment_summary"]["success"],
        "onsite_expected_count": onsite_expected_count,
        "unpaid_count": len(unpaid_decision_rows),
        "unpaid_names": [row.display_name for row in unpaid_decision_rows],
        "current_fill": current_fill,
        "min_required": min_fill_required,
        "below_minimum": bool(min_fill_required and current_fill < min_fill_required),
        "unit": "команд" if tournament.is_doubles() else "участников",
        "window_ends_at": tournament.get_postpayment_window_ends_at(),
    }
    context["can_start_with_current_roster"] = bool(
        postpayment_decision_required
        and not tournament.bracket_generated
        and tournament.status
        not in (TournamentStatus.CANCELLED, TournamentStatus.COMPLETED)
        and current_fill >= 2
    )
    if tournament.club_id:
        context["club"] = tournament.club
        context["is_club_panel"] = True
    return render(request, "tournaments/manage.html", context)


@login_required
def tournament_postpayment_onsite(request: HttpRequest, slug: str) -> HttpResponse:
    """GET — подтверждение, POST — переключение постоплаты на оплату на корте."""
    tournament = get_object_or_404(Tournament, slug=slug)
    user = cast(User, request.user)
    invoice_raw = (
        request.POST.get("invoice") or request.GET.get("invoice") or ""
    ).strip()
    invoice_id: int | None = None
    if invoice_raw:
        try:
            invoice_id = int(invoice_raw)
        except (TypeError, ValueError):
            messages.error(request, "Ссылка на смену способа оплаты недействительна.")
            return redirect("tournament_detail", slug=slug)

    if request.method == "POST":
        try:
            payment = switch_postpayment_to_onsite(
                tournament, user, invoice_id=invoice_id
            )
        except RegistrationPaymentError as exc:
            messages.error(request, str(exc))
            return redirect("tournament_detail", slug=slug)
        notify_postpayment_switched_to_onsite(tournament, user, payment.amount)
        messages.success(
            request,
            "Способ оплаты изменён на «Оплата на корте». Онлайн-счёт отменён — "
            "организатор подтвердит получение взноса на месте.",
        )
        # Если все оставшиеся участники оплатили или выбрали оплату на корте —
        # автоматически пробуем финализировать окно постоплаты (без автоотмены).
        tournament.refresh_from_db()
        if (
            tournament.postpayment_window_started_at is not None
            and tournament.status
            not in (TournamentStatus.CANCELLED, TournamentStatus.COMPLETED)
            and not tournament.bracket_generated
            and not get_pending_postpayment_invoices(tournament).exists()
            and not get_pending_postpayment_users(tournament)
        ):
            finalize_postpayment_window(tournament)
        return redirect("tournament_detail", slug=slug)

    if tournament.status in (TournamentStatus.CANCELLED, TournamentStatus.COMPLETED):
        messages.error(
            request, "Турнир отменён или завершён — изменить способ оплаты нельзя."
        )
        return redirect("tournament_detail", slug=slug)
    if tournament.bracket_generated:
        messages.error(request, "Турнир уже запущен — изменить способ оплаты нельзя.")
        return redirect("tournament_detail", slug=slug)
    if not tournament.allow_onsite_payment or not tournament.allow_postpayment:
        messages.error(request, "Оплата на корте недоступна для этого турнира.")
        return redirect("tournament_detail", slug=slug)
    if not user_is_registered(tournament, user):
        messages.error(request, "Вы не зарегистрированы в этом турнире.")
        return redirect("tournament_detail", slug=slug)
    if has_received_entry_payment(tournament, user):
        messages.info(request, "Взнос уже оплачен.")
        return redirect("tournament_detail", slug=slug)
    if tournament.registration_coverages.filter(user=user).exists():
        messages.info(request, "Участие уже покрыто тарифом или FT.")
        return redirect("tournament_detail", slug=slug)
    if has_onsite_payment(tournament, user):
        messages.info(request, "Для вас уже выбрана оплата на корте.")
        return redirect("tournament_detail", slug=slug)

    invoice_qs = tournament.postpayment_invoices.filter(user=user)
    invoice: TournamentPostpaymentInvoice | None = None
    if invoice_id is not None:
        invoice = invoice_qs.filter(pk=invoice_id).first()
        if invoice is None:
            messages.error(request, "Счёт постоплаты не найден.")
            return redirect("tournament_detail", slug=slug)
        if invoice.status == TournamentPostpaymentInvoice.Status.PAID:
            messages.info(request, "Этот счёт уже оплачен.")
            return redirect("tournament_detail", slug=slug)
        if invoice.status not in (
            TournamentPostpaymentInvoice.Status.PENDING,
            TournamentPostpaymentInvoice.Status.EXPIRED,
        ):
            messages.error(request, "Счёт постоплаты уже закрыт.")
            return redirect("tournament_detail", slug=slug)
    else:
        invoice = (
            invoice_qs.filter(
                status__in=(
                    TournamentPostpaymentInvoice.Status.PENDING,
                    TournamentPostpaymentInvoice.Status.EXPIRED,
                )
            )
            .order_by("-pk")
            .first()
        )
        if invoice is None and tournament.postpayment_window_started_at is not None:
            messages.error(request, "Активный счёт постоплаты не найден.")
            return redirect("tournament_detail", slug=slug)

    amount = (
        invoice.amount
        if invoice is not None
        else get_tournament_entry_amount(tournament, user)
    )
    payment_url = ""
    if (
        invoice is not None
        and invoice.status == TournamentPostpaymentInvoice.Status.PENDING
        and tournament.postpayment_window_started_at is not None
    ):
        payment_url = (
            f"{reverse('payment_preview')}"
            f"?type=tournament&id={tournament.pk}&invoice={invoice.pk}"
        )

    return render(
        request,
        "tournaments/postpayment_onsite_confirm.html",
        {
            "tournament": tournament,
            "invoice": invoice,
            "invoice_id": invoice.pk if invoice is not None else "",
            "amount": amount,
            "payment_url": payment_url,
            **_get_club_panel_context_for_tournament(request, tournament),
        },
    )


@login_required
@require_POST
def tournament_manage_confirm_onsite_payment(
    request: HttpRequest, slug: str, payment_id: int
) -> HttpResponse:
    """Подтвердить фактическое получение взноса на корте с проверкой прав и CSRF."""
    tournament = get_object_or_404(Tournament, slug=slug)
    if not _can_manage_tournament(request, tournament):
        return HttpResponseForbidden("Нет доступа к управлению этим турниром.")
    payment = get_object_or_404(
        TournamentOnsitePayment, tournament=tournament, pk=payment_id
    )
    try:
        confirmed = confirm_onsite_payment(
            tournament, payment.pk, received_by=cast(User, request.user)
        )
    except RegistrationPaymentError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            (
                "Получение взноса на корте подтверждено."
                if confirmed
                else "Получение этого взноса уже подтверждено."
            ),
        )
    return redirect("tournament_manage", slug=slug)


@login_required
@require_POST
def tournament_manage_receive_postpayment(
    request: HttpRequest, slug: str, invoice_id: int
) -> HttpResponse:
    """Зарегистрировать фактическую передачу взноса вместо оплаты по ссылке."""
    tournament = get_object_or_404(Tournament, slug=slug)
    if not _can_manage_tournament(request, tournament):
        return HttpResponseForbidden("Нет доступа к управлению этим турниром.")
    try:
        receive_postpayment_on_court(
            tournament, invoice_id, received_by=cast(User, request.user)
        )
    except RegistrationPaymentError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "Взнос получен на корте. Счёт постоплаты закрыт.")
    return redirect("tournament_manage", slug=slug)


def _tournament_manage_get_tournament(request, slug):
    """Get TVD tournament by slug; check access (staff or club admin/manager); return None if no access."""
    t = _tournament_manage_get_any_tournament(request, slug)
    if t is None:
        return None
    if not _is_tvd(t):
        messages.error(
            request,
            "Управление доступно только для турниров формата «Группы + плей-офф».",
        )
        return None
    return t


@login_required
def tournament_manage_generate_bracket(request: HttpRequest, slug: str) -> HttpResponse:
    """POST: ручной запуск турнира для любого формата без ожидания дедлайна."""
    if request.method != "POST":
        return redirect("tournament_manage", slug=slug)
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    requested_mode = request.POST.get("pairing_mode")
    if requested_mode in PairingMode.values and not tournament.bracket_generated:
        if requested_mode == PairingMode.MANUAL and not supports_manual_pairing(
            tournament
        ):
            messages.error(
                request,
                "Этот формат турнира не поддерживает ручное формирование пар.",
            )
            return redirect("tournament_manage", slug=slug)
        tournament.pairing_mode = requested_mode
        tournament.save(update_fields=["pairing_mode", "updated_at"])
    pending_users = get_pending_postpayment_users(tournament)
    if (
        tournament.allow_postpayment
        and tournament.postpayment_window_started_at is None
        and pending_users
    ):
        from .postpayment import PostpaymentWindowError

        try:
            invoice_count, fancoin_settled = open_postpayment_window(tournament)
        except PostpaymentWindowError as exc:
            messages.error(request, str(exc))
            return redirect("tournament_manage", slug=slug)
        summary = format_postpayment_open_summary(tournament, invoice_count)
        if fancoin_settled:
            messages.success(
                request,
                f"Списано FT у {fancoin_settled} участников. {summary}",
            )
        if invoice_count:
            messages.info(
                request,
                f"Запущено окно постоплаты. {summary} "
                "Сетка будет сформирована после оплаты или по истечении срока.",
            )
        elif not fancoin_settled:
            messages.info(
                request,
                f"Окно постоплаты: {summary}",
            )
        return redirect("tournament_manage", slug=slug)
    if tournament.postpayment_window_started_at is not None:
        progress = get_postpayment_progress(tournament)
        force_start_with_current_roster = request.POST.get(
            "allow_unpaid"
        ) == "1" and is_postpayment_decision_required(tournament)
        if (
            bool(progress["completed"])
            or not pending_users
            or force_start_with_current_roster
        ):
            ok, msg = finalize_postpayment_window(
                tournament,
                allow_unpaid=force_start_with_current_roster,
            )
            if ok:
                messages.success(request, msg)
            else:
                messages.warning(request, msg)
            if ok and tournament.uses_manual_pairing():
                return redirect("tournament_manage_pairs", slug=slug)
        elif is_postpayment_decision_required(tournament):
            messages.warning(
                request,
                "Срок постоплаты истёк, но есть неоплатившие участники. "
                "Примите оплату на корте, исключите их или подтвердите запуск "
                "турнира с текущим составом.",
            )
        else:
            messages.info(
                request,
                "Окно постоплаты уже запущено. Сетка будет сформирована после завершения окна.",
            )
        return redirect("tournament_manage", slug=slug)
    ok, msg, _ = _tournament_manual_generate(tournament)
    if ok:
        messages.success(request, msg)
        if tournament.uses_manual_pairing():
            return redirect("tournament_manage_pairs", slug=slug)
    else:
        messages.warning(request, msg)
    return redirect("tournament_manage", slug=slug)


def _manual_pair_round_views(tournament: Tournament, state) -> tuple[list, list[dict]]:
    """Собрать данные кругов для страницы ручных пар.

    Args:
        tournament: Турнир.
        state: Состояние ручного формирования пар.

    Returns:
        tuple[list, list[dict]]: Все участники и представление кругов.
    """
    entities = load_entities(tournament)
    rounds: list[dict] = []
    for round_item in state.rounds:
        if tournament.format == TournamentFormat.SINGLE_ELIMINATION:
            options = (
                entities
                if round_item.index == 1
                else get_round_winners(tournament, round_item.index - 1)
            )
        else:
            options = entities
        matches = []
        for match in round_item.matches:
            matches.append(
                {
                    "match": match,
                    "editable": (
                        match.status
                        not in (
                            Match.MatchStatus.COMPLETED,
                            Match.MatchStatus.WALKOVER,
                            Match.MatchStatus.CANCELLED,
                        )
                        and not match.is_bye_match()
                    ),
                    "token_a": match_entity_token(match, 1) or "",
                    "token_b": match_entity_token(match, 2) or "",
                    "is_bye": match.is_bye_match(),
                }
            )
        rounds.append(
            {
                "index": round_item.index,
                "label": round_item.label,
                "is_complete": round_item.is_complete,
                "matches": matches,
                "options": options,
                "played_count": sum(
                    1
                    for item in round_item.matches
                    if item.status
                    in (Match.MatchStatus.COMPLETED, Match.MatchStatus.WALKOVER)
                ),
                "total_count": len(round_item.matches),
            }
        )
    return entities, rounds


def _render_manual_pairs(
    request,
    tournament: Tournament,
    *,
    form_pairs: list[dict[str, str]] | None = None,
    form_leftover: str = "",
    form_error: str = "",
    auto_next: bool | None = None,
    status: int = 200,
):
    """Отрисовать страницу ручного формирования пар.

    Args:
        request: HTTP-запрос.
        tournament: Турнир.
        form_pairs: Пары из отправленной формы.
        form_leftover: Отдыхающий участник из формы.
        form_error: Текст ошибки формы.
        auto_next: Значение переключателя автопродолжения.
        status: HTTP-статус ответа.

    Returns:
        HttpResponse: Страница пар.
    """
    state = pairing_state(tournament)
    entities, rounds = _manual_pair_round_views(tournament, state)
    submitted = form_pairs or []
    row_count = max(1, len(state.eligible) // 2, len(submitted))
    left_over_required = bool(state.can_build and len(state.eligible) % 2 == 1)
    postpayment_progress = (
        get_postpayment_progress(tournament)
        if tournament.postpayment_window_started_at is not None
        else None
    )
    return render(
        request,
        "tournaments/manage_pairs.html",
        {
            "tournament": tournament,
            "state": state,
            "entities": entities,
            "round_views": rounds,
            "builder_rows": range(row_count),
            "initial_pairs": submitted,
            "initial_leftover": form_leftover,
            "form_error": form_error,
            "auto_next": (
                tournament.manual_pairing_auto_next_rounds
                if auto_next is None
                else auto_next
            ),
            "requires_leftover": left_over_required,
            "next_url": request.get_full_path(),
            "is_doubles": tournament.is_doubles(),
            "postpayment_pending": bool(
                postpayment_progress and not postpayment_progress["completed"]
            ),
            "postpayment_pending_count": (
                int(postpayment_progress["pending"])
                if postpayment_progress and not postpayment_progress["completed"]
                else 0
            ),
        },
        status=status,
    )


@login_required
def tournament_manage_pairs(request, slug):
    """Страница ручного формирования пар турнира."""
    if request.method != "GET":
        return redirect("tournament_manage_pairs", slug=slug)
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    from .manual_stages import has_manual_stages

    if has_manual_stages(tournament):
        return redirect("tournament_manage_stages", slug=slug)
    if not supports_manual_pairing(tournament):
        messages.error(
            request,
            "Ручное формирование пар доступно для олимпийской системы "
            "и кругового турнира.",
        )
        return redirect("tournament_manage", slug=slug)
    if not tournament.uses_manual_pairing() and tournament.bracket_generated:
        messages.info(
            request,
            "Турнир запущен в автоматическом режиме — пары уже распределены системой.",
        )
        return redirect("tournament_manage", slug=slug)
    return _render_manual_pairs(request, tournament)


@login_required
def tournament_manage_pairs_start(request, slug):
    """POST: запустить турнир в ручном режиме и перейти к составлению пар."""
    if request.method != "POST":
        return redirect("tournament_manage_pairs", slug=slug)
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    if not supports_manual_pairing(tournament):
        messages.error(
            request,
            "Этот формат турнира не поддерживает ручное формирование пар.",
        )
        return redirect("tournament_manage", slug=slug)
    if not tournament.bracket_generated:
        tournament.pairing_mode = PairingMode.MANUAL
        tournament.save(update_fields=["pairing_mode", "updated_at"])
    if tournament.postpayment_window_started_at is not None:
        progress = get_postpayment_progress(tournament)
        force_start_with_current_roster = request.POST.get(
            "allow_unpaid"
        ) == "1" and is_postpayment_decision_required(tournament)
        if not bool(progress["completed"]) and not force_start_with_current_roster:
            messages.info(
                request,
                "Сначала завершите окно постоплаты: турнир запустится "
                "после оплаты или после явного запуска с текущим составом.",
            )
            return redirect("tournament_manage", slug=slug)
        ok, msg = finalize_postpayment_window(
            tournament, allow_unpaid=force_start_with_current_roster
        )
        if ok:
            messages.success(request, msg)
            return redirect("tournament_manage_pairs", slug=slug)
        messages.warning(request, msg)
        return redirect("tournament_manage", slug=slug)
    ok, msg = start_manual_tournament(tournament)
    if ok:
        messages.success(request, msg)
    else:
        messages.warning(request, msg)
    return redirect("tournament_manage_pairs", slug=slug)


@login_required
def tournament_manage_pairs_save(request, slug):
    """POST: сохранить круг пар и создать матчи."""
    if request.method != "POST":
        return redirect("tournament_manage_pairs", slug=slug)
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    if not tournament.manual_pairing_has_started():
        messages.error(request, "Сначала запустите турнир в ручном режиме.")
        return redirect("tournament_manage_pairs", slug=slug)

    submitted: list[dict[str, str]] = []
    index = 1
    while f"pair_{index}_a" in request.POST or f"pair_{index}_b" in request.POST:
        submitted.append(
            {
                "a": (request.POST.get(f"pair_{index}_a") or "").strip(),
                "b": (request.POST.get(f"pair_{index}_b") or "").strip(),
            }
        )
        index += 1
    submitted = [pair for pair in submitted if pair["a"] or pair["b"]]
    incomplete = [pair for pair in submitted if not pair["a"] or not pair["b"]]
    if not submitted:
        return _render_manual_pairs(
            request,
            tournament,
            form_pairs=[],
            form_error="Добавьте хотя бы одну пару.",
            status=400,
        )
    if incomplete:
        return _render_manual_pairs(
            request,
            tournament,
            form_pairs=submitted,
            form_error="В каждой паре должны быть выбраны оба участника.",
            status=400,
        )

    auto_next = request.POST.get("auto_next") == "1"
    allow_rematch = request.POST.get("allow_rematch") == "1"
    leftover_token = (request.POST.get("leftover_token") or "").strip()
    try:
        flat_tokens = [token for pair in submitted for token in (pair["a"], pair["b"])]
        entities = parse_pair_tokens(tournament, flat_tokens)
        pairs = [
            (entities[position], entities[position + 1])
            for position in range(0, len(entities), 2)
        ]
        leftover = (
            parse_pair_tokens(tournament, [leftover_token])[0]
            if leftover_token
            else None
        )
    except ManualPairingError as exc:
        return _render_manual_pairs(
            request,
            tournament,
            form_pairs=submitted,
            form_leftover=leftover_token,
            form_error=str(exc),
            auto_next=auto_next,
            status=400,
        )

    try:
        ok, msg = save_manual_round(
            tournament,
            pairs=pairs,
            leftover=leftover,
            auto_next=auto_next,
            allow_rematch=allow_rematch,
        )
    except ManualPairingError as exc:
        return _render_manual_pairs(
            request,
            tournament,
            form_pairs=submitted,
            form_leftover=leftover_token,
            form_error=str(exc),
            auto_next=auto_next,
            status=400,
        )
    if ok:
        messages.success(request, msg)
    else:
        messages.warning(request, msg)
    return redirect("tournament_manage_pairs", slug=slug)


@login_required
def tournament_manage_pair_update(request, slug, pk):
    """POST: изменить участников ещё не сыгранной пары."""
    if request.method != "POST":
        return redirect("tournament_manage_pairs", slug=slug)
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    match = get_object_or_404(Match, tournament=tournament, pk=pk)
    tokens = [
        (request.POST.get("token_a") or "").strip(),
        (request.POST.get("token_b") or "").strip(),
    ]
    if not all(tokens):
        messages.error(request, "Выберите обоих участников пары.")
        return redirect("tournament_manage_pairs", slug=slug)
    try:
        entity_a, entity_b = parse_pair_tokens(tournament, tokens)
    except ManualPairingError as exc:
        messages.error(request, str(exc))
        return redirect("tournament_manage_pairs", slug=slug)
    try:
        ok, msg = update_manual_pair(
            tournament,
            match=match,
            entity_a=entity_a,
            entity_b=entity_b,
            allow_rematch=request.POST.get("allow_rematch") == "1",
        )
    except ManualPairingError as exc:
        messages.error(request, str(exc))
        return redirect("tournament_manage_pairs", slug=slug)
    if ok:
        messages.success(request, msg)
    else:
        messages.warning(request, msg)
    return redirect("tournament_manage_pairs", slug=slug)


@login_required
def tournament_manage_pairs_settings(request, slug):
    """POST: переключить автоматическое продолжение ручных кругов."""
    if request.method != "POST":
        return redirect("tournament_manage_pairs", slug=slug)
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    if not tournament.manual_pairing_has_started():
        messages.error(request, "Ручной режим ещё не запущен.")
        return redirect("tournament_manage_pairs", slug=slug)
    auto_next = request.POST.get("auto_next") == "1"
    tournament.manual_pairing_auto_next_rounds = auto_next
    tournament.save(update_fields=["manual_pairing_auto_next_rounds", "updated_at"])
    if (
        auto_next
        and tournament.format == TournamentFormat.ROUND_ROBIN
        and tournament.bracket_generated
    ):
        ok, msg = ensure_round_robin_schedule(tournament)
        if ok:
            messages.success(request, "Настройка сохранена. " + msg)
        elif "уже созданы" in msg:
            messages.success(request, "Настройка сохранена.")
        else:
            tournament.manual_pairing_auto_next_rounds = False
            tournament.save(
                update_fields=["manual_pairing_auto_next_rounds", "updated_at"]
            )
            messages.warning(
                request,
                "Автоматическое продолжение не включено: "
                f"{msg} Составьте следующие туры вручную.",
            )
        return redirect("tournament_manage_pairs", slug=slug)
    if auto_next and tournament.format == TournamentFormat.SINGLE_ELIMINATION:
        maybe_autoadvance_manual(tournament)
        messages.success(
            request,
            "Настройка сохранена. Следующий круг создастся автоматически.",
        )
        return redirect("tournament_manage_pairs", slug=slug)
    messages.success(request, "Настройка следующих кругов сохранена.")
    return redirect("tournament_manage_pairs", slug=slug)


@login_required
@require_POST
def tournament_manage_enable_retroactive(
    request: HttpRequest, slug: str
) -> HttpResponse:
    """POST: восстановить отменённый или прошедший турнир в ретроактивный режим."""
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    try:
        enable_retroactive_mode(tournament)
    except RetroactiveTournamentError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            "Режим ручного ввода включён (без списания FT и промежуточных уведомлений). "
            "Можно редактировать состав, оплаты, этапы и результаты.",
        )
    return redirect("tournament_manage", slug=slug)


@login_required
@require_POST
def tournament_manage_set_retroactive_payment(
    request: HttpRequest, slug: str
) -> HttpResponse:
    """POST: вручную установить статус оплаты участника в ретроактивном турнире."""
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    user_id = _parse_int_post(request, "user_id")
    state = (request.POST.get("payment_state") or "").strip()
    if not user_id:
        messages.warning(request, "Не указан участник.")
        return redirect("tournament_manage", slug=slug)
    target_user = get_object_or_404(User, pk=user_id)
    amount_raw = (request.POST.get("amount") or "").strip().replace(",", ".")
    amount: Decimal | None = None
    if amount_raw:
        try:
            amount = Decimal(amount_raw)
        except Exception:
            messages.error(request, "Некорректная сумма взноса.")
            return redirect("tournament_manage", slug=slug)
    try:
        label = set_retroactive_payment_status(
            tournament,
            target_user,
            cast(RetroactivePaymentState, state),
            actor=cast(User, request.user),
            amount=amount,
        )
    except RetroactiveTournamentError as exc:
        messages.error(request, str(exc))
    else:
        display_name = target_user.get_full_name() or target_user.email
        messages.success(
            request, f"{display_name}: статус оплаты обновлён — «{label}»."
        )
    return redirect("tournament_manage", slug=slug)


@login_required
def tournament_manage_cancel(request, slug):
    """POST: ручная отмена турнира из панели управления."""
    if request.method != "POST":
        return redirect("tournament_manage", slug=slug)
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    if tournament.status == TournamentStatus.COMPLETED:
        messages.warning(request, "Завершённый турнир нельзя отменить.")
        return redirect("tournament_manage", slug=slug)
    if tournament.status == TournamentStatus.CANCELLED:
        messages.info(request, "Турнир уже отменён.")
        return redirect("tournament_manage", slug=slug)
    was_retroactive = bool(tournament.is_retroactive)
    cancel_tournament(
        tournament,
        notify_message=(
            f"Турнир «{tournament.name}» отменён администратором. "
            "Лимит регистраций на турниры восстановлен (+1)."
        ),
    )
    if was_retroactive:
        messages.success(
            request,
            "Турнир отменён без отправки уведомлений и без операций с FT.",
        )
    else:
        messages.success(request, "Турнир отменён.")
    return redirect("tournament_manage", slug=slug)


@login_required
def tournament_manage_extend_registration(
    request: HttpRequest, slug: str
) -> HttpResponse:
    """POST: продлить дедлайн регистрации из панели управления."""
    return _manage_registration_window(request, slug, reopening=False)


@login_required
def tournament_manage_reopen(request: HttpRequest, slug: str) -> HttpResponse:
    """POST: возобновить набор после отмены турнира."""
    return _manage_registration_window(request, slug, reopening=True)


def _manage_registration_window(
    request: HttpRequest, slug: str, *, reopening: bool
) -> HttpResponse:
    """Проверить общую форму и сохранить ошибочный ввод без изменения турнира."""
    if request.method != "POST":
        return redirect("tournament_manage", slug=slug)
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")

    form = TournamentRegistrationWindowForm(
        request.POST,
        tournament=tournament,
        reopening=reopening,
        auto_id="reopen-%s" if reopening else "extend-%s",
    )
    if form.is_valid():
        deadline = cast(datetime, form.cleaned_data["registration_deadline"])
        start_date = cast(date | None, form.cleaned_data["start_date"])
        start_time = cast(time | None, form.cleaned_data["start_time"])
        try:
            if reopening:
                assert start_date is not None
                reopen_tournament(
                    tournament,
                    start_date=start_date,
                    start_time=start_time,
                    registration_deadline=deadline,
                )
            else:
                extend_registration(
                    tournament,
                    start_date=start_date,
                    start_time=start_time,
                    registration_deadline=deadline,
                )
        except TournamentLifecycleError as exc:
            form.add_error(exc.field if exc.field in form.fields else None, str(exc))
        else:
            messages.success(
                request,
                (
                    "Набор на турнир возобновлён."
                    if reopening
                    else "Дедлайн регистрации продлён."
                ),
            )
            return redirect("tournament_manage", slug=slug)
    return tournament_manage(request, slug, lifecycle_form=form)


def _player_in_full_team(tournament, player_id: int) -> bool:
    """Игрок уже в полной команде (player2 заполнен) в этом турнире."""
    return bool(
        tournament.teams.filter(
            models.Q(player1_id=player_id) | models.Q(player2_id=player_id),
            player2__isnull=False,
        ).exists()
    )


@login_required
def tournament_manage_compose_pair(request, slug):
    """POST: составить пару (два игрока → одна команда) для парного турнира."""
    if request.method != "POST":
        return redirect("tournament_manage", slug=slug)
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None or not tournament.is_doubles():
        messages.error(request, "Действие доступно только для парного турнира.")
        return redirect("tournament_manage", slug=slug)
    if tournament.bracket_generated and not tournament.is_retroactive:
        messages.warning(request, "Группы уже сформированы, менять команды нельзя.")
        return redirect("tournament_manage", slug=slug)
    player1_id = _parse_int_post(request, "player1_id")
    player2_id = _parse_int_post(request, "player2_id")
    if not player1_id or not player2_id:
        messages.warning(request, "Выберите обоих игроков.")
        return redirect("tournament_manage", slug=slug)
    if player1_id == player2_id:
        messages.warning(request, "Выберите двух разных игроков.")
        return redirect("tournament_manage", slug=slug)
    player1 = get_object_or_404(Player, pk=player1_id)
    player2 = get_object_or_404(Player, pk=player2_id)

    solo1 = tournament.teams.filter(player1_id=player1_id, player2__isnull=True).first()
    solo2 = tournament.teams.filter(player1_id=player2_id, player2__isnull=True).first()

    if solo1:
        if _player_in_full_team(tournament, player2_id):
            messages.error(
                request,
                f"{player2.get_display_name()} уже в другой полной команде. Нельзя добавить в пару повторно.",
            )
            return redirect("tournament_manage", slug=slug)
        solo1.player2 = player2
        solo1.save(update_fields=["player2"])
        if solo2 and solo2.pk != solo1.pk:
            solo2.delete()
        messages.success(request, f"Пара составлена: {solo1.get_display_name()}.")
    elif solo2:
        if _player_in_full_team(tournament, player1_id):
            messages.error(
                request,
                f"{player1.get_display_name()} уже в другой полной команде. Нельзя добавить в пару повторно.",
            )
            return redirect("tournament_manage", slug=slug)
        solo2.player2 = player1
        solo2.save(update_fields=["player2"])
        if solo1 and solo1.pk != solo2.pk:
            solo1.delete()
        messages.success(request, f"Пара составлена: {solo2.get_display_name()}.")
    else:
        if _player_in_full_team(tournament, player1_id):
            messages.error(
                request,
                f"{player1.get_display_name()} уже в полной команде. Один игрок — одна команда в турнире.",
            )
            return redirect("tournament_manage", slug=slug)
        if _player_in_full_team(tournament, player2_id):
            messages.error(
                request,
                f"{player2.get_display_name()} уже в полной команде. Один игрок — одна команда в турнире.",
            )
            return redirect("tournament_manage", slug=slug)
        existing = tournament.teams.filter(
            models.Q(player1_id=player1_id, player2_id=player2_id)
            | models.Q(player1_id=player2_id, player2_id=player1_id),
        ).first()
        if existing:
            messages.info(request, "Такая пара уже зарегистрирована.")
        else:
            TournamentTeam.objects.create(
                tournament=tournament,
                player1=player1,
                player2=player2,
            )
            messages.success(
                request,
                f"Пара создана: {player1.get_display_name()} / {player2.get_display_name()}.",
            )
    return redirect("tournament_manage", slug=slug)


@login_required
def tournament_manage_generate_groups(request: HttpRequest, slug: str) -> HttpResponse:
    """Сформировать группы через общую проверку прав и ожидания постоплаты."""
    if request.method != "POST":
        return redirect("tournament_manage", slug=slug)
    tournament = _tournament_manage_get_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    return tournament_manage_generate_bracket(request, slug)


@login_required
def tournament_manage_generate_playoffs(request, slug):
    """POST: сформировать плей-офф ТВД (HTMX)."""
    if request.method != "POST":
        return redirect("tournament_manage", slug=slug)
    tournament = _tournament_manage_get_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    ok, msg = tvd_generate_playoffs(tournament)
    if ok:
        messages.success(request, msg)
    else:
        messages.warning(request, msg)
    return redirect("tournament_manage", slug=slug)


@login_required
def tournament_manage_finalize(request, slug):
    """POST: завершить турнир ТВД (HTMX)."""
    if request.method != "POST":
        return redirect("tournament_manage", slug=slug)
    tournament = _tournament_manage_get_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    ok, msg = tvd_check_and_finalize(tournament)
    if ok:
        messages.success(request, msg)
    else:
        messages.warning(request, msg)
    return redirect("tournament_manage", slug=slug)


def _tvd_group_member_key(member, is_doubles):
    """Ключ участника группы для сопоставления с матчами (player_id или team_id)."""
    return member.team_id if is_doubles else member.player_id


@login_required
def tournament_manage_intermediate_results(request, slug):
    """GET: промежуточные результаты после группового этапа — кто в основную сетку, кто в утешительную."""
    tournament = _tournament_manage_get_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    tvd_groups = list(
        tournament.tvd_groups.prefetch_related(
            "members__player__user",
            "members__team__player1__user",
            "members__team__player2__user",
        ).order_by("order")
    )
    if not tvd_groups:
        messages.warning(request, "Группы ещё не сформированы.")
        return redirect("tournament_manage", slug=slug)
    if not tvd_is_group_stage_complete(tournament):
        messages.warning(
            request, "Групповой этап ещё не завершён. Завершите все матчи групп."
        )
        return redirect("tournament_manage", slug=slug)
    group_count = len(tvd_groups)
    is_doubles = tournament.is_doubles()
    group_tables = []
    main_advancing = []
    consolation_advancing = []
    for group in tvd_groups:
        group_matches = list(
            Match.objects.filter(
                tournament=tournament,
                tvd_group=group,
                tvd_stage=TVD_STAGE_GROUP,
                status__in=(Match.MatchStatus.COMPLETED, Match.MatchStatus.WALKOVER),
            )
            .select_related("player1", "player2", "team1", "team2")
            .prefetch_related("result_proposals")
        )
        member_has_rt = {}
        member_rating_delta = {}
        for m in group_matches:
            if is_doubles:
                e1, e2 = m.team1_id, m.team2_id
            else:
                e1, e2 = m.player1_id, m.player2_id
            if e1 is None or e2 is None:
                continue
            member_rating_delta[e1] = member_rating_delta.get(e1, 0) + (
                m.rating_delta_player1 or 0
            )
            member_rating_delta[e2] = member_rating_delta.get(e2, 0) + (
                m.rating_delta_player2 or 0
            )
            if not m.winner_id and not m.winner_team_id:
                continue
            if m.is_walkover_loss():
                winner_id = m.winner_team_id if is_doubles else m.winner_id
                loser_id = e2 if winner_id == e1 else e1
                member_has_rt[loser_id] = True
        members = list(group.members.order_by("final_place", "seed"))
        rows = []
        for m in members:
            key = _tvd_group_member_key(m, is_doubles)
            place = m.final_place or 0
            display_name = m.get_entity_display()
            has_win = m.wins > 0
            has_rt = member_has_rt.get(key, False)
            rating_delta_sum = member_rating_delta.get(key, 0)
            if place == 1 or place == 2:
                dest = "main"
                main_advancing.append(
                    {
                        "group_name": group.name,
                        "place": place,
                        "display_name": display_name,
                        "has_win": has_win,
                        "has_rt": has_rt,
                        "rating_delta_sum": rating_delta_sum,
                    }
                )
            elif place == 3 and group_count >= 3:
                dest = "consolation"
                consolation_advancing.append(
                    {
                        "group_name": group.name,
                        "display_name": display_name,
                        "has_win": has_win,
                        "has_rt": has_rt,
                        "rating_delta_sum": rating_delta_sum,
                    }
                )
            else:
                dest = None
            rows.append(
                {
                    "place": place,
                    "display_name": display_name,
                    "wins": m.wins,
                    "losses": m.losses,
                    "games": f"{m.games_won}:{m.games_lost}",
                    "games_won": m.games_won,
                    "games_lost": m.games_lost,
                    "destination": dest,
                    "has_win": has_win,
                    "has_rt": has_rt,
                    "rating_delta_sum": rating_delta_sum,
                }
            )
        group_tables.append({"group": group, "rows": rows})
    can_create_main = tournament.status != TournamentStatus.PLAYOFFS
    has_consolation_matches = Match.objects.filter(
        tournament=tournament, is_consolation=True
    ).exists()
    can_create_consolation = (
        group_count >= 3 and consolation_advancing and not has_consolation_matches
    )
    context = {
        "tournament": tournament,
        "group_tables": group_tables,
        "main_advancing": main_advancing,
        "consolation_advancing": consolation_advancing,
        "group_count": group_count,
        "has_consolation": group_count >= 3,
        "not_playoffs_yet": can_create_main or can_create_consolation,
        "can_create_main": can_create_main,
        "can_create_consolation": can_create_consolation,
    }
    return render(request, "tournaments/manage_intermediate_results.html", context)


@login_required
def tournament_manage_intermediate_generate_main(request, slug):
    """POST: создать только основную сетку (формат olympic или circular)."""
    if request.method != "POST":
        return redirect("tournament_manage_intermediate_results", slug=slug)
    tournament = _tournament_manage_get_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    bracket_format = (request.POST.get("format") or "olympic").strip().lower()
    if bracket_format not in ("olympic", "circular"):
        bracket_format = "olympic"
    ok, msg = tvd_generate_main_bracket(tournament, bracket_format=bracket_format)
    if ok:
        messages.success(request, msg)
    else:
        messages.warning(request, msg)
    return redirect("tournament_manage_intermediate_results", slug=slug)


@login_required
def tournament_manage_intermediate_generate_consolation(request, slug):
    """POST: создать только утешительную сетку (формат olympic или circular)."""
    if request.method != "POST":
        return redirect("tournament_manage_intermediate_results", slug=slug)
    tournament = _tournament_manage_get_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    bracket_format = (request.POST.get("format") or "olympic").strip().lower()
    if bracket_format not in ("olympic", "circular"):
        bracket_format = "olympic"
    ok, msg = tvd_generate_consolation_bracket(
        tournament, bracket_format=bracket_format
    )
    if ok:
        messages.success(request, msg)
    else:
        messages.warning(request, msg)
    return redirect("tournament_manage_intermediate_results", slug=slug)


def _get_players_available_to_add_queryset(tournament):
    """QuerySet игроков, которых можно добавить в турнир (до формирования групп или в ретро-режиме)."""
    if getattr(tournament, "bracket_generated", False) and not getattr(
        tournament, "is_retroactive", False
    ):
        return Player.objects.none()
    if tournament.status in (TournamentStatus.COMPLETED, TournamentStatus.CANCELLED):
        return Player.objects.none()
    base_queryset = Player.objects.filter(user__isnull=False)
    if tournament.club_id:
        base_queryset = base_queryset.filter(
            user__club_memberships__club_id=tournament.club_id,
            user__club_memberships__status=ClubMemberStatus.ACTIVE,
        ).distinct()
    if tournament.is_doubles():
        full_team_player_ids = set(
            tournament.teams.filter(player2__isnull=False).values_list(
                "player1_id", "player2_id"
            )
        )
        flat = set()
        for a, b in full_team_player_ids:
            if a:
                flat.add(a)
            if b:
                flat.add(b)
        flat |= set(
            tournament.teams.filter(player2__isnull=True).values_list(
                "player1_id", flat=True
            )
        )
        return (
            base_queryset.exclude(pk__in=flat)
            .select_related("user")
            .order_by("user__last_name", "user__first_name")
        )
    participants_ids = tournament.participants.values_list("pk", flat=True)
    return (
        base_queryset.exclude(pk__in=participants_ids)
        .select_related("user")
        .order_by("user__last_name", "user__first_name")
    )


@login_required
def tournament_manage_search_participants(request, slug):
    """GET ?q=... — поиск участников по имени или телефону для добавления в турнир. JSON."""
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        from django.http import JsonResponse

        return JsonResponse({"results": []})
    q = (request.GET.get("q") or "").strip()
    if len(q) < 2:
        from django.http import JsonResponse

        return JsonResponse({"results": []})
    # Фильтрация в Python: в SQLite LOWER() не переводит кириллицу в нижний регистр
    q_lower = q.lower()
    candidates = list(_get_players_available_to_add_queryset(tournament)[:500])
    results = []
    for p in candidates:
        if len(results) >= 50:
            break
        last = (p.user.last_name or "").lower()
        first = (p.user.first_name or "").lower()
        phone = (p.user.phone or "").lower()
        if q_lower in last or q_lower in first or q_lower in phone:
            uc_str = f"{p.ntrp_level:.2f}" if p.ntrp_level is not None else "—"
            rating_str = f"{p.total_points:.0f}" if p.total_points is not None else "—"
            results.append(
                {
                    "id": p.pk,
                    "display": f"{p.get_display_name()} (УС: {uc_str}, Р: {rating_str}) — {p.user.phone or '—'}",
                }
            )
    from django.http import JsonResponse

    return JsonResponse({"results": results})


def _tournament_manage_player_already_in(tournament, player) -> tuple[bool, str | None]:
    """Проверить, что игрок уже в турнире. Возвращает (already_in, error_message)."""
    if tournament.is_doubles():
        if tournament.teams.filter(
            player1_id=player.pk, player2__isnull=False
        ).exists():
            return True, "Игрок уже в полной команде в этом турнире."
        if tournament.teams.filter(player2_id=player.pk).exists():
            return True, "Игрок уже в полной команде в этом турнире."
        if tournament.teams.filter(player1_id=player.pk, player2__isnull=True).exists():
            return True, "Игрок уже добавлен (ожидает партнёра)."
        return False, None
    else:
        if tournament.participants.filter(pk=player.pk).exists():
            return True, "Игрок уже в списке участников."
        return False, None


@login_required
def tournament_manage_add_participant(request, slug):
    """POST: добавить участника по player_id. При отсутствии оплаты — редирект на страницу выбора."""
    if request.method != "POST":
        return redirect("tournament_manage", slug=slug)
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    if tournament.status in (TournamentStatus.COMPLETED, TournamentStatus.CANCELLED):
        messages.warning(request, "Редактирование состава закрыто.")
        return redirect("tournament_manage", slug=slug)
    player_id = _parse_int_post(request, "player_id")
    if not player_id:
        messages.warning(request, "Выберите участника.")
        return redirect("tournament_manage", slug=slug)
    player = get_object_or_404(Player, pk=player_id)
    already, err = _tournament_manage_player_already_in(tournament, player)
    if already:
        messages.warning(request, err)
        return redirect("tournament_manage", slug=slug)
    if _tournament_requires_entry_payment(tournament) and not tournament.is_retroactive:
        if not TournamentEntryPayment.objects.filter(
            tournament=tournament, user_id=player.user_id
        ).exists():
            return redirect(
                "tournament_manage_add_participant_confirm",
                slug=slug,
                player_id=player.pk,
            )
    _do_add_participant_to_tournament(tournament, player)
    messages.success(request, f"Участник добавлен: {player.get_display_name()}.")
    return redirect("tournament_manage", slug=slug)


def _do_add_participant_to_tournament(tournament, player):
    """Добавить участника в турнир (participants или solo-команда)."""
    if tournament.is_doubles():
        TournamentTeam.objects.create(
            tournament=tournament, player1=player, player2=None
        )
    else:
        tournament.participants.add(player)


@login_required
def tournament_manage_add_participant_confirm(request, slug, player_id):
    """Страница выбора: участник не оплатил — добавить всё равно или отправить уведомление об оплате."""
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    player = get_object_or_404(Player, pk=player_id)
    if not _tournament_requires_entry_payment(tournament):
        _do_add_participant_to_tournament(tournament, player)
        messages.success(
            request,
            f"Участник добавлен: {player.get_display_name()}.",
        )
        return redirect("tournament_manage", slug=slug)
    if tournament.is_doubles():
        already = tournament.teams.filter(
            models.Q(player1_id=player_id) | models.Q(player2_id=player_id)
        ).exists()
    else:
        already = tournament.participants.filter(pk=player_id).exists()
    if already:
        messages.info(request, "Участник уже добавлен.")
        return redirect("tournament_manage", slug=slug)
    context = {
        "tournament": tournament,
        "player": player,
    }
    return render(request, "tournaments/manage_add_participant_confirm.html", context)


@login_required
def tournament_manage_add_participant_force(request, slug):
    """POST: добавить участника без проверки оплаты (player_id)."""
    if request.method != "POST":
        return redirect("tournament_manage", slug=slug)
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    player_id = _parse_int_post(request, "player_id")
    if not player_id:
        messages.warning(request, "Выберите участника.")
        return redirect("tournament_manage", slug=slug)
    player = get_object_or_404(Player, pk=player_id)
    if tournament.is_doubles():
        if tournament.teams.filter(player1_id=player_id, player2__isnull=True).exists():
            messages.info(request, "Игрок уже добавлен (ожидает партнёра).")
            return redirect("tournament_manage", slug=slug)
        if (
            tournament.teams.filter(player1_id=player_id)
            .filter(player2__isnull=False)
            .exists()
            or tournament.teams.filter(player2_id=player_id).exists()
        ):
            messages.warning(request, "Игрок уже в полной команде.")
            return redirect("tournament_manage", slug=slug)
    else:
        if tournament.participants.filter(pk=player_id).exists():
            messages.info(request, "Игрок уже в списке участников.")
            return redirect("tournament_manage", slug=slug)
    _do_add_participant_to_tournament(tournament, player)
    messages.success(
        request,
        f"Участник добавлен без проверки оплаты: {player.get_display_name()}.",
    )
    return redirect("tournament_manage", slug=slug)


@login_required
def tournament_manage_send_payment_notification(request, slug):
    """POST: отправить участнику уведомление со ссылкой на оплату (player_id). После оплаты он будет добавлен автоматически."""
    if request.method != "POST":
        return redirect("tournament_manage", slug=slug)
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    player_id = _parse_int_post(request, "player_id")
    if not player_id:
        messages.warning(request, "Выберите участника.")
        return redirect("tournament_manage", slug=slug)
    player = get_object_or_404(Player, pk=player_id)
    payment_url = reverse("payment_preview") + f"?type=tournament&id={tournament.id}"
    if tournament.is_doubles():
        msg = (
            f"Администратор приглашает вас оплатить участие в турнире «{tournament.name}». "
            "После оплаты завершите регистрацию на странице турнира (выберите партнёра или создайте команду)."
        )
    else:
        msg = (
            f"Администратор приглашает вас оплатить участие в турнире «{tournament.name}». "
            "После оплаты вы будете добавлены в турнир автоматически."
        )
    create_notification(
        user=player.user,
        message=msg,
        url=payment_url,
        event_key="tournament.payment_requested",
    )
    if tournament.is_doubles():
        messages.success(
            request,
            f"Уведомление об оплате отправлено {player.get_display_name()}. "
            "После оплаты участник сможет завершить регистрацию на странице турнира.",
        )
    else:
        messages.success(
            request,
            f"Уведомление об оплате отправлено {player.get_display_name()}. "
            "После оплаты участник будет добавлен в турнир автоматически.",
        )
    return redirect("tournament_manage", slug=slug)


def _build_refund_feedback_url(
    refund: TournamentEntryRefundRequest, request=None
) -> str:
    """Ссылка на форму обратной связи с подставленной темой и текстом для возврата (путь или absolute_uri)."""
    from urllib.parse import quote

    subject = f"Возврат взноса — турнир «{refund.tournament.name}»"
    user = refund.user
    user_display = user.get_display_name() or f"ID {user.pk}"
    removed_str = (
        refund.removed_at.strftime("%d.%m.%Y %H:%M") if refund.removed_at else "—"
    )
    message = (
        f"Заявка на возврат: {refund.refund_ref}\n"
        f"Участник: {user_display}, User ID: {user.pk}\n"
        f"Турнир: «{refund.tournament.name}», ID: {refund.tournament_id}\n"
        f"Сумма к возврату: {refund.amount} руб.\n"
        f"Дата удаления с турнира: {removed_str}\n\n"
        "Прошу вернуть средства за участие в турнире."
    )
    path = (
        reverse("support_feedback")
        + f"?subject={quote(subject)}&message={quote(message)}"
    )
    if request:
        return str(request.build_absolute_uri(path))
    from django.conf import settings

    base = getattr(settings, "SITE_URL", None) or ""
    return str((base.rstrip("/") + path) if base else path)


def _notify_removed_participant_refund(
    request, user, tournament, refund: TournamentEntryRefundRequest
):
    """Уведомление в ЛК и в Telegram о снятии с турнира и возврате взноса."""
    ref_url = _build_refund_feedback_url(refund, request)
    msg_lk = (
        f"Вы сняты с турнира «{tournament.name}». Взнос за участие был оплачен. "
        "Для возврата средств обратитесь к администратору через форму обратной связи."
    )
    try:
        create_notification(
            user=user,
            message=msg_lk,
            url=ref_url,
            event_key="tournament.removed_refund",
        )
    except Exception as e:
        logger.exception(
            "Notification create failed for removed participant refund (user=%s): %s",
            user.pk,
            e,
        )
    try:
        from apps.telegram_bot import notifications as tg

        tg.notify_tournament_removed_refund(user, tournament, ref_url)
    except Exception as e:
        logger.warning("notify_tournament_removed_refund telegram: %s", e)


def _notify_removed_participant_no_refund(request, user, tournament):
    """Уведомление в ЛК о снятии с турнира (без возврата — взнос не оплачивался)."""
    tour_url = request.build_absolute_uri(
        reverse("tournament_detail", args=[tournament.slug])
    )
    msg_lk = f"Вы сняты с турнира «{tournament.name}»."
    try:
        create_notification(
            user=user, message=msg_lk, url=tour_url, event_key="tournament.removed"
        )
    except Exception as e:
        logger.exception(
            "Notification create failed for removed participant (user=%s): %s",
            user.pk,
            e,
        )


@login_required
@transaction.atomic
def tournament_manage_remove_participant(
    request: HttpRequest, slug: str
) -> HttpResponse:
    """POST: удалить участника (player_id для одиночного, team_id для парного). При оплаченном взносе — заявка на возврат и уведомление."""
    if request.method != "POST":
        return redirect("tournament_manage", slug=slug)
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    tournament = cast(
        Tournament, Tournament.objects.select_for_update().get(pk=tournament.pk)
    )
    if (
        getattr(tournament, "bracket_generated", False)
        and not tournament.is_retroactive
    ):
        messages.error(
            request, "Нельзя удалять участников после формирования групп/сетки."
        )
        return redirect("tournament_manage", slug=slug)
    team_id = _parse_int_post(request, "team_id")
    player_id = _parse_int_post(request, "player_id")
    removed_users: list[User] = []

    if tournament.is_doubles() and team_id:
        team = get_object_or_404(
            TournamentTeam.objects.select_for_update(),
            pk=team_id,
            tournament=tournament,
        )
        if tournament.is_retroactive and _team_has_matches(tournament, team.pk):
            messages.error(
                request,
                "Команда уже участвует в матчах турнира — сначала удалите её матчи.",
            )
            return redirect("tournament_manage", slug=slug)
        for p in [team.player1, team.player2]:
            if p:
                removed_users.append(p.user)
        team.delete()
    elif not tournament.is_doubles() and player_id:
        player = get_object_or_404(Player, pk=player_id)
        if not tournament.participants.filter(pk=player_id).exists():
            messages.warning(request, "Участник не найден в турнире.")
            return redirect("tournament_manage", slug=slug)
        if tournament.is_retroactive and _player_has_matches(tournament, player.pk):
            messages.error(
                request,
                "Участник уже добавлен в матчи турнира — сначала удалите его матчи.",
            )
            return redirect("tournament_manage", slug=slug)
        removed_users.append(player.user)
        tournament.participants.remove(player)
    else:
        messages.warning(request, "Укажите участника или команду для удаления.")
        return redirect("tournament_manage", slug=slug)

    if not tournament.is_retroactive:
        for user in removed_users:
            close_expected_onsite_payments(
                tournament, user=user, reason="registration_removed"
            )
            cancel_pending_entry_invoice(tournament, user)
            refund = create_entry_refund_request(tournament, user)
            if refund is not None:
                _notify_removed_participant_refund(request, user, tournament, refund)
            else:
                _notify_removed_participant_no_refund(request, user, tournament)

    if (
        tournament.postpayment_decision_required_at is not None
        and not is_postpayment_decision_required(tournament)
    ):
        tournament.postpayment_decision_required_at = None
        tournament.save(
            update_fields=["postpayment_decision_required_at", "updated_at"]
        )

    messages.success(request, "Участник(и) удалены из турнира.")
    return redirect("tournament_manage", slug=slug)


@login_required
def tournament_manage_withdraw_participant(request, slug):
    """POST: снять участника после старта кругового турнира (walkover + условный FT)."""
    if request.method != "POST":
        return redirect("tournament_manage", slug=slug)
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")

    from .withdraw import withdraw_participant

    team_id = _parse_int_post(request, "team_id")
    player_id = _parse_int_post(request, "player_id")
    if tournament.is_doubles() and team_id:
        team = get_object_or_404(TournamentTeam, pk=team_id, tournament=tournament)
        ok, msg = withdraw_participant(tournament, team=team, withdrawn_by=request.user)
    elif not tournament.is_doubles() and player_id:
        player = get_object_or_404(Player, pk=player_id)
        ok, msg = withdraw_participant(
            tournament, player=player, withdrawn_by=request.user
        )
    else:
        messages.warning(request, "Укажите участника или команду для снятия.")
        return redirect("tournament_manage", slug=slug)

    if ok:
        messages.success(request, msg)
    else:
        messages.error(request, msg)
    return redirect("tournament_manage", slug=slug)


def _parse_int_post(request, key, default=None):
    val = request.POST.get(key)
    if val is None or str(val).strip() == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _parse_walkover_penalty(request) -> float:
    """Прочитать штраф Walkover (неявки) из POST: skip_penalty или сумма."""
    from .overdue import resolve_no_show_penalty
    from .rating import WALKOVER_NO_SHOW_PENALTY

    skip = str(request.POST.get("skip_penalty") or "").strip().lower()
    if skip in ("1", "on", "true", "yes"):
        return 0.0
    raw = request.POST.get("walkover_penalty")
    if raw is None or str(raw).strip() == "":
        return float(WALKOVER_NO_SHOW_PENALTY)
    try:
        return resolve_no_show_penalty(float(str(raw).replace(",", ".")))
    except (TypeError, ValueError):
        return float(WALKOVER_NO_SHOW_PENALTY)


def _post_flag(request, key: str) -> bool:
    """True, если POST-флаг отмечен."""
    return str(request.POST.get(key) or "").strip().lower() in (
        "1",
        "on",
        "true",
        "yes",
    )


def _parse_walkover_side_penalty(request, side: int) -> float:
    """Штраф одной стороны: skip_penalty_sideN или walkover_penalty_sideN."""
    from .overdue import resolve_no_show_penalty
    from .rating import WALKOVER_NO_SHOW_PENALTY

    if _post_flag(request, f"skip_penalty_side{side}"):
        return 0.0
    raw = request.POST.get(f"walkover_penalty_side{side}")
    if raw is None or str(raw).strip() == "":
        return _parse_walkover_penalty(request)
    try:
        return resolve_no_show_penalty(float(str(raw).replace(",", ".")))
    except (TypeError, ValueError):
        return float(WALKOVER_NO_SHOW_PENALTY)


@login_required
@transaction.atomic
def tournament_manage_match_result(
    request: HttpRequest, slug: str, pk: int
) -> HttpResponse:
    """Сохранить свежий ручной результат, рейтинг и обязательные уведомления вместе."""
    from django.utils import timezone

    from .match_locking import lock_match, lock_match_participants
    from .proposal_service import notify_participants_match_result_confirmed
    from .score_validation import ProposalValidationError, validate_match_score

    fallback_url = _get_safe_next_url(
        request, reverse("tournament_manage", kwargs={"slug": slug})
    )

    if request.method != "POST":
        return redirect(fallback_url)
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    match = get_object_or_404(Match, tournament=tournament, pk=pk)
    from .manual_stages import result_is_locked

    if result_is_locked(match):
        messages.warning(
            request, "Результат зафиксирован: на его основе уже создан следующий этап."
        )
        return redirect(fallback_url)
    current = lock_match(match.pk)
    if current is None or current.tournament_id != tournament.pk:
        messages.warning(request, "Матч не найден или его контекст изменился.")
        return redirect(fallback_url)
    match = current
    tournament.refresh_from_db(fields=["status"])
    if tournament.status in (TournamentStatus.CANCELLED, TournamentStatus.COMPLETED):
        messages.warning(
            request,
            "В отмененном или завершенном турнире изменение результатов недоступно.",
        )
        return redirect(fallback_url)
    if match.status not in (
        Match.MatchStatus.SCHEDULED,
        Match.MatchStatus.IN_PROGRESS,
        Match.MatchStatus.COMPLETED,
        Match.MatchStatus.WALKOVER,
    ):
        messages.warning(request, "Матч отменён или ещё не готов к игре.")
        return redirect(fallback_url)
    lock_match_participants(match)
    if match.is_bye_match() or bool(match.team1_id) != bool(match.team2_id):
        messages.warning(request, "В матче должны быть две полноценные стороны.")
        return redirect(fallback_url)
    result_fields = (
        "winner_id",
        "winner_team_id",
        "status",
        "walkover_no_show_side1",
        "walkover_no_show_side2",
        "player1_set1",
        "player2_set1",
        "player1_set2",
        "player2_set2",
        "player1_set3",
        "player2_set3",
    )
    previous_result = tuple(getattr(match, field) for field in result_fields)
    is_walkover = request.POST.get("walkover") in ("1", "on", "true", "yes")
    score1 = _parse_int_post(request, "score1")
    score2 = _parse_int_post(request, "score2")
    set2_p1 = _parse_int_post(request, "set2_p1")
    set2_p2 = _parse_int_post(request, "set2_p2")
    set3_p1 = _parse_int_post(request, "set3_p1")
    set3_p2 = _parse_int_post(request, "set3_p2")
    winner_id = _parse_int_post(request, "winner_id")
    winner_team_id = _parse_int_post(request, "winner_team_id")
    is_doubles_match = match.team1_id and match.team2_id
    if is_doubles_match:
        if not winner_team_id or winner_team_id not in (match.team1_id, match.team2_id):
            messages.warning(request, "Укажите победившую команду.")
            return redirect(fallback_url)
        winner_team = match.team1 if winner_team_id == match.team1_id else match.team2
        if winner_team is None:
            messages.warning(request, "В матче должны быть две полноценные стороны.")
            return redirect(fallback_url)
        match.winner_team = winner_team
        match.winner = winner_team.player1
    else:
        if not match.player1_id or not match.player2_id:
            messages.warning(request, "В матче должны быть две полноценные стороны.")
            return redirect(fallback_url)
        if not winner_id:
            messages.warning(request, "Укажите победителя.")
            return redirect(fallback_url)
        if winner_id not in (match.player1_id, match.player2_id):
            messages.warning(request, "Победитель должен быть одним из игроков матча.")
            return redirect(fallback_url)
        match.winner = match.player1 if winner_id == match.player1_id else match.player2
        match.winner_team = None
    match.walkover_no_show_side1 = False
    match.walkover_no_show_side2 = False
    if is_walkover:
        match.status = Match.MatchStatus.WALKOVER
        match.is_nonstandard_score = False
        if match.winner_id == match.player1_id or (
            is_doubles_match and match.winner_team_id == match.team1_id
        ):
            match.player1_set1 = 6
            match.player2_set1 = 0
            match.player1_set2 = 6
            match.player2_set2 = 0
        else:
            match.player1_set1 = 0
            match.player2_set1 = 6
            match.player1_set2 = 0
            match.player2_set2 = 6
        match.player1_set3 = None
        match.player2_set3 = None
    else:
        scores = ((score1, score2), (set2_p1, set2_p2), (set3_p1, set3_p2))
        allow_nonstandard = request.POST.get("allow_nonstandard") == "1"
        try:
            validate_match_score(match, scores, allow_nonstandard=allow_nonstandard)
        except ProposalValidationError as exc:
            messages.error(request, str(exc))
            return redirect(fallback_url)
        for index, (first, second) in enumerate(scores, start=1):
            setattr(match, f"player1_set{index}", first)
            setattr(match, f"player2_set{index}", second)
        # Проверка согласованности: победитель должен выиграть больше сетов по введённому счёту
        winner_entity_id = (
            match.winner_id
            if not is_doubles_match
            else (match.winner_team.player1_id if match.winner_team else None)
        )
        sets_p1 = sum(
            1
            for a, b in [
                (match.player1_set1, match.player2_set1),
                (match.player1_set2, match.player2_set2),
                (match.player1_set3, match.player2_set3),
            ]
            if a is not None and b is not None and a > b
        )
        sets_p2 = sum(
            1
            for a, b in [
                (match.player1_set1, match.player2_set1),
                (match.player1_set2, match.player2_set2),
                (match.player1_set3, match.player2_set3),
            ]
            if a is not None and b is not None and b > a
        )
        winner_won_more = (
            (winner_entity_id == match.player1_id and sets_p1 > sets_p2)
            or (winner_entity_id == match.player2_id and sets_p2 > sets_p1)
            or (
                is_doubles_match
                and match.winner_team_id == match.team1_id
                and sets_p1 > sets_p2
            )
            or (
                is_doubles_match
                and match.winner_team_id == match.team2_id
                and sets_p2 > sets_p1
            )
        )
        if (sets_p1 + sets_p2) >= 1 and not winner_won_more:
            messages.error(
                request,
                "Счёт не соответствует выбранному победителю: по введённым геймам выигрывает другой участник. "
                "Проверьте порядок полей: слева — первый игрок (сверху), справа — второй (снизу). "
                "Если вы ввели счёт верно, но перепутали колонки — внесите снова, поменяв числа местами.",
            )
            return redirect(fallback_url)
        match.is_nonstandard_score = bool(allow_nonstandard)
        match.status = Match.MatchStatus.COMPLETED
    if previous_result == tuple(getattr(match, field) for field in result_fields):
        messages.info(
            request, "Результат не изменился — повторные уведомления не создавались."
        )
        return redirect(fallback_url)
    match.completed_datetime = timezone.now()
    match.rating_status = Match.RatingCalcStatus.PENDING
    match.save()
    match.result_proposals.filter(status=Match.ProposalStatus.PENDING).update(
        status=Match.ProposalStatus.REJECTED
    )
    if tournament.is_retroactive:
        messages.success(
            request,
            "Результат сохранён без отправки промежуточных уведомлений.",
        )
    else:
        notify_participants_match_result_confirmed(match, walkover=is_walkover)
        messages.success(
            request, "Результат сохранён. Уведомления участникам сохранены в очереди."
        )
    return redirect(fallback_url)


@login_required
@transaction.atomic
def tournament_manage_match_deadline(
    request: HttpRequest, slug: str, pk: int
) -> HttpResponse:
    """POST: вручную изменить дедлайн незавершённого матча на странице управления."""
    from datetime import datetime, time

    from django.utils import timezone

    from .match_locking import lock_match, lock_match_participants

    if request.method != "POST":
        return redirect("tournament_manage", slug=slug)
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    match = get_object_or_404(Match, tournament=tournament, pk=pk)
    from .manual_stages import result_is_locked

    if result_is_locked(match):
        messages.warning(request, "Результат зафиксирован следующим этапом турнира.")
        return redirect("tournament_manage_stages", slug=slug)

    current = lock_match(match.pk)
    if current is None or current.tournament_id != tournament.pk:
        messages.warning(request, "Матч не найден или его контекст изменился.")
        return redirect("tournament_manage", slug=slug)
    match = current
    tournament.refresh_from_db(fields=["status"])
    if tournament.status == TournamentStatus.CANCELLED:
        messages.warning(
            request,
            "В отменённом турнире изменение дедлайна недоступно.",
        )
        return redirect("tournament_manage", slug=slug)
    if (
        tournament.status == TournamentStatus.COMPLETED
        and not match.can_reopen_by_deadline()
    ):
        messages.warning(
            request,
            "В завершённом турнире изменение дедлайна недоступно.",
        )
        return redirect("tournament_manage", slug=slug)
    if match.status in (Match.MatchStatus.COMPLETED, Match.MatchStatus.WALKOVER):
        if not match.can_reopen_by_deadline():
            messages.warning(
                request,
                "Нельзя изменить дедлайн у завершённого матча.",
            )
            return redirect("tournament_manage", slug=slug)
    elif match.status not in (
        Match.MatchStatus.SCHEDULED,
        Match.MatchStatus.IN_PROGRESS,
    ):
        messages.warning(
            request, "Изменение дедлайна отменённого или неготового матча недоступно."
        )
        return redirect("tournament_manage", slug=slug)

    raw = (request.POST.get("deadline") or "").strip()
    if not raw:
        messages.warning(request, "Укажите дату дедлайна.")
        return redirect("tournament_manage", slug=slug)
    try:
        deadline_date = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        messages.warning(request, "Некорректная дата дедлайна.")
        return redirect("tournament_manage", slug=slug)

    old_deadline = match.deadline
    old_date = timezone.localtime(old_deadline).date() if old_deadline else None
    if old_date is not None and deadline_date == old_date:
        messages.info(
            request,
            "Дедлайн не изменился — уведомления участникам не отправлялись.",
        )
        return redirect("tournament_manage", slug=slug)

    match.deadline = timezone.make_aware(
        datetime.combine(deadline_date, time(23, 59, 59))
    )
    match.deadline_overdue_notified_at = None
    if match.is_deadline_auto_rt():
        from .overdue import revert_deadline_auto_rt

        revert_deadline_auto_rt(match, new_deadline=match.deadline)
    elif match.is_no_show_walkover():
        from .overdue import revert_no_show_walkover

        revert_no_show_walkover(match, new_deadline=match.deadline)
    else:
        lock_match_participants(match)
        match.save(update_fields=["deadline", "deadline_overdue_notified_at"])

    from .utils import notify_participants_match_deadline_changed

    notified, email_scheduled = notify_participants_match_deadline_changed(
        match,
        old_deadline=old_deadline,
        new_deadline=match.deadline,
    )
    messages.success(
        request,
        (
            f"Дедлайн матча обновлён: до {deadline_date.strftime('%d.%m.%Y')}. "
            f"Уведомления сохранены для участников "
            f"(личный кабинет: {notified}, email запланировано: {email_scheduled})."
        ),
    )
    return redirect("tournament_manage", slug=slug)


@login_required
def tournament_manage_match_walkover(request, slug, pk):
    """POST: проставить или изменить Walkover (неявку) одной или обеим сторонам."""
    from .overdue import apply_no_show_walkover

    if request.method != "POST":
        return redirect("tournament_manage", slug=slug)
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return redirect("tournament_list")
    match = get_object_or_404(Match, tournament=tournament, pk=pk)
    from .manual_stages import result_is_locked

    if result_is_locked(match):
        messages.warning(request, "Результат зафиксирован следующим этапом турнира.")
        return redirect("tournament_manage_stages", slug=slug)

    is_edit = match.is_no_show_walkover() or match.is_deadline_auto_rt()
    if tournament.status == TournamentStatus.CANCELLED:
        messages.warning(
            request,
            "В отменённом турнире изменение результатов недоступно.",
        )
        return redirect("tournament_manage", slug=slug)
    if tournament.status == TournamentStatus.COMPLETED and not is_edit:
        messages.warning(
            request,
            "В завершённом турнире изменение результатов недоступно.",
        )
        return redirect("tournament_manage", slug=slug)
    if match.status in (Match.MatchStatus.COMPLETED, Match.MatchStatus.WALKOVER):
        if not is_edit:
            messages.warning(request, "Матч уже завершён.")
            return redirect("tournament_manage", slug=slug)

    is_doubles_match = bool(match.team1_id and match.team2_id)
    side1 = _post_flag(request, "walkover_side1")
    side2 = _post_flag(request, "walkover_side2")
    penalty_side1 = _parse_walkover_side_penalty(request, 1)
    penalty_side2 = _parse_walkover_side_penalty(request, 2)
    try:
        if not side1 and not side2:
            if is_doubles_match:
                loser_team_id = _parse_int_post(request, "walkover_loser_team_id")
                if not loser_team_id or loser_team_id not in (
                    match.team1_id,
                    match.team2_id,
                ):
                    messages.warning(
                        request,
                        "Отметьте участника или команду с Walkover (неявкой).",
                    )
                    return redirect("tournament_manage", slug=slug)
                loser_team = (
                    match.team1 if loser_team_id == match.team1_id else match.team2
                )
                apply_no_show_walkover(
                    match,
                    loser_team=loser_team,
                    penalty=_parse_walkover_penalty(request),
                    replace=is_edit,
                )
            else:
                loser_id = _parse_int_post(request, "walkover_loser_id")
                if not loser_id or loser_id not in (
                    match.player1_id,
                    match.player2_id,
                ):
                    messages.warning(
                        request,
                        "Отметьте участника с Walkover (неявкой).",
                    )
                    return redirect("tournament_manage", slug=slug)
                loser = match.player1 if loser_id == match.player1_id else match.player2
                apply_no_show_walkover(
                    match,
                    loser=loser,
                    penalty=_parse_walkover_penalty(request),
                    replace=is_edit,
                )
        else:
            apply_no_show_walkover(
                match,
                side1_no_show=side1,
                side2_no_show=side2,
                penalty_side1=penalty_side1 if side1 else 0.0,
                penalty_side2=penalty_side2 if side2 else 0.0,
                replace=is_edit,
            )
    except ValueError as exc:
        messages.warning(request, str(exc))
        return redirect("tournament_manage", slug=slug)

    match.refresh_from_db()
    s1, s2 = match.get_no_show_sides()
    d1 = abs(float(match.rating_delta_player1 or 0.0))
    d2 = abs(float(match.rating_delta_player2 or 0.0))
    parts = []
    if s1:
        parts.append(f"{match.get_player1_display()} −{d1:g}")
    if s2:
        parts.append(f"{match.get_player2_display()} −{d2:g}")
    verb = "сохранён" if is_edit else "проставлен"
    if s1 and s2:
        extra = "победителя нет."
    else:
        extra = "матч закрыт без игры."
    messages.success(
        request,
        f"Walkover (неявка) {verb}: {', '.join(parts)}. {extra}",
    )
    return redirect("tournament_manage", slug=slug)


def tournament_tables_list(request):
    """Страница «Турнирные таблицы» — список турниров с краткой статистикой."""
    city = (request.GET.get("city") or "").strip()
    status = (request.GET.get("status") or "").strip()
    club_filter = (request.GET.get("club") or "").strip()

    tournaments = (
        Tournament.objects.all()
        .select_related("club")
        .prefetch_related(
            "participants__user",
            "matches",
            "fan_results",
            "allowed_categories",
        )
    )
    if city:
        tournaments = filter_field_contains_ci(
            tournaments, "city", city, annotation="_tables_list_city_l"
        )
    if status:
        tournaments = tournaments.filter(status=status)
    if club_filter == CLUB_FILTER_PLATFORM:
        tournaments = tournaments.filter(club__isnull=True)
    elif club_filter == CLUB_FILTER_CLUB_ONLY:
        tournaments = tournaments.filter(club__isnull=False)
    elif club_filter:
        tournaments = tournaments.filter(club__slug=club_filter)

    tournaments = list(order_with_cancelled_last(tournaments, "-start_date"))
    # Добавляем статистику для каждого турнира
    for t in tournaments:
        main_matches = t.matches.filter(is_consolation=False)
        matches_total = main_matches.count()
        matches_completed = main_matches.filter(
            status__in=["completed", "walkover"]
        ).count()
        t.participants_count = t.participants.count()
        t.matches_total = matches_total
        t.matches_completed = matches_completed
        t.matches_pending = matches_total - matches_completed
        t.progress_pct = (
            int(100 * matches_completed / matches_total) if matches_total > 0 else 0
        )
    context = {
        "tournaments": tournaments,
        "current_city": city,
        "current_status": status,
        "tables_list_club_filter": club_filter,
        "club_filter_choices": club_filter_choices_for_tournament_lists(),
    }
    return render(request, "tournaments/tables_list.html", context)


@login_required_with_message(
    "Детали турнирной таблицы доступны только для зарегистрированных пользователей."
)
def tournament_tables_detail(request, slug):
    """Детальная страница турнирной таблицы: графики, диаграммы, полная статистика."""
    tournament = get_object_or_404(
        Tournament.objects.select_related("club").prefetch_related(
            "matches__player1__user",
            "matches__player2__user",
            "matches__winner__user",
            "matches__team1__player1__user",
            "matches__team1__player2__user",
            "matches__team2__player1__user",
            "matches__team2__player2__user",
            "participants__user",
            "fan_results__player__user",
            "allowed_categories",
        ),
        slug=slug,
    )
    from .manual_stages import has_manual_stages

    if has_manual_stages(tournament):
        return redirect("tournament_detail", slug=slug)
    is_fan = _is_fan(tournament)
    is_olympic = _is_olympic(tournament)
    is_tvd = _is_tvd(tournament)
    is_round_robin = _is_round_robin(tournament)
    if tournament.is_doubles():
        participants = []
        for team in tournament.teams.filter(player2__isnull=False).select_related(
            "player1__user", "player2__user"
        ):
            participants.extend([team.player1, team.player2])
        participants = list({p.id: p for p in participants}.values())
        participants.sort(key=lambda p: -p.total_points)
    else:
        participants = list(
            tournament.participants.select_related("user").order_by("-total_points")
        )

    if is_round_robin:
        rr_standings = compute_standings(tournament)
        if tournament.status == "completed":
            fan_results_map = {
                r.player_id: r.fan_points
                for r in tournament.fan_results.select_related("player")
            }
        else:
            fan_results_map = {}
        standings = [
            {
                "place": row["place"],
                "player": row["player"],
                "team": row.get("team"),
                "fan_result": None,
                "fan_points": row["points"],
                "round_eliminated": "—",
                "rating_points": fan_results_map.get(
                    row["team"].player1_id if row.get("team") else row["player"].id
                ),
                "matches": row.get("matches"),
                "wins": row.get("wins"),
                "losses": row.get("losses"),
                "sets": row.get("sets"),
                "games": row.get("games"),
            }
            for row in rr_standings
        ]
    elif is_olympic:
        # Олимпийская система: таблица по итоговому месту (place из TournamentPlayerResult)
        results_by_place = list(
            tournament.fan_results.filter(place__isnull=False)
            .select_related("player__user")
            .order_by("place")
        )
        if tournament.is_doubles():
            # Парные: по одному ряду на команду (у обоих игроков одинаковые place и fan_points)
            seen_places = set()
            standings = []
            for r in results_by_place:
                if r.place in seen_places:
                    continue
                seen_places.add(r.place)
                team = (
                    tournament.teams.filter(
                        Q(player1=r.player) | Q(player2=r.player), player2__isnull=False
                    )
                    .select_related("player1__user", "player2__user")
                    .first()
                )
                standings.append(
                    {
                        "place": r.place,
                        "player": team.player1 if team else r.player,
                        "team": team,
                        "fan_result": r,
                        "fan_points": r.fan_points,
                        "round_eliminated": f"Место {r.place}",
                    }
                )
        else:
            standings = [
                {
                    "place": r.place,
                    "player": r.player,
                    "team": None,
                    "fan_result": r,
                    "fan_points": r.fan_points,
                    "round_eliminated": f"Место {r.place}",
                }
                for r in results_by_place
            ]
    elif is_tvd:
        # ТВД: таблица по итоговому месту (place из TournamentPlayerResult), как в итогах турнира
        results_by_place = list(
            tournament.fan_results.filter(place__isnull=False)
            .select_related("player__user")
            .order_by("place")
        )
        standings = [
            {
                "place": r.place,
                "player": r.player,
                "team": None,
                "fan_result": r,
                "fan_points": r.fan_points,
                "round_eliminated": f"Место {r.place}",
            }
            for r in results_by_place
        ]
    elif is_fan:
        standings = _build_bracket_standings(tournament, is_fan, is_olympic)
    else:
        standings = [
            {"place": i, "player": player} for i, player in enumerate(participants, 1)
        ]

    # Матчи по раундам
    matches = tournament.matches.order_by(
        "is_consolation", "round_index", "round_order"
    )
    matches_by_round = []
    for k, group in groupby(matches, key=lambda m: (m.round_name, m.is_consolation)):
        matches_by_round.append((k[0], k[1], list(group)))

    # Статистика для графиков
    main_matches = tournament.matches.filter(is_consolation=False)
    status_counts = defaultdict(int)
    for m in main_matches:
        status_counts[m.status or "scheduled"] += 1
    chart_status_labels = []
    chart_status_data = []
    status_display = {
        "completed": "Завершён",
        "walkover": "Без игры",
        "scheduled": "Запланирован",
        "in_progress": "В процессе",
        "cancelled": "Отменён",
    }
    for status in ["completed", "walkover", "scheduled", "in_progress", "cancelled"]:
        if status_counts[status] > 0:
            chart_status_labels.append(status_display.get(status, status))
            chart_status_data.append(status_counts[status])

    # Распределение очков по раундам вылета (для FAN и ТВД)
    round_points = defaultdict(int)
    if is_fan or is_tvd:
        for r in tournament.fan_results.all():
            round_points[r.round_eliminated] += 1
    chart_round_labels = []
    chart_round_data = []
    round_display = {
        "winner": "Победитель",
        "final": "Финалист",
        "sf": "Полуфинал",
        "r2": "2 круг",
        "r1": "1 круг",
    }
    for rk in ["winner", "final", "sf", "r2", "r1"]:
        if round_points[rk] > 0:
            chart_round_labels.append(round_display.get(rk, rk))
            chart_round_data.append(round_points[rk])

    # Рейтинг участников (для гистограммы) — подписи = имена, не «Место N»
    participants_by_rating = sorted(
        [p for p in participants if p.total_points],
        key=lambda p: -float(p.total_points or 0),
    )[:20]
    ratings_sorted = [float(p.total_points) for p in participants_by_rating]
    ratings_labels = [str(p) for p in participants_by_rating]

    dashboard = build_tables_dashboard(
        tournament,
        is_round_robin=is_round_robin,
        is_fan=is_fan,
        is_tvd=is_tvd,
        participants=participants,
        chart_status_labels=chart_status_labels,
        chart_status_data=chart_status_data,
        chart_round_labels=chart_round_labels,
        chart_round_data=chart_round_data,
        ratings_labels=ratings_labels,
        ratings_sorted=ratings_sorted,
    )
    tables_charts_config = json.dumps(dashboard.charts, ensure_ascii=False)

    context = {
        "tournament": tournament,
        "is_fan": is_fan,
        "is_olympic": is_olympic,
        "is_tvd": is_tvd,
        "is_round_robin": is_round_robin,
        "participants": participants,
        "standings": standings,
        "matches_by_round": matches_by_round,
        "show_chart_status": dashboard.show_flags["show_chart_status"],
        "show_chart_rounds": dashboard.show_flags["show_chart_rounds"],
        "show_chart_ratings": dashboard.show_flags["show_chart_ratings"],
        "show_chart_timeline": dashboard.show_flags["show_chart_timeline"],
        "show_chart_sets": dashboard.show_flags["show_chart_sets"],
        "show_chart_character": dashboard.show_flags["show_chart_character"],
        "show_chart_deltas": dashboard.show_flags["show_chart_deltas"],
        "show_insights": dashboard.show_flags["show_insights"],
        "show_heatmap": dashboard.show_flags["show_heatmap"],
        "tables_charts_config": tables_charts_config,
        "insights": dashboard.insights,
        "heatmap": dashboard.heatmap,
        "participants_count": dashboard.kpi["participants_count"],
        "matches_total": dashboard.kpi["matches_total"],
        "matches_completed": dashboard.kpi["matches_completed"],
        "progress_pct": dashboard.kpi["progress_pct"],
        "kpi_sets_played": dashboard.kpi["sets_played"],
        "kpi_games_total": dashboard.kpi["games_total"],
        "kpi_avg_games": dashboard.kpi["avg_games"],
        "kpi_three_set_pct": dashboard.kpi["three_set_pct"],
        "kpi_tiebreaks": dashboard.kpi["tiebreaks"],
        "kpi_walkovers": dashboard.kpi["walkovers"],
        **_get_photo_upload_prompt_context(request, tournament),
    }
    return render(request, "tournaments/tables_detail.html", context)


def champions_league(request):
    """Champions League page."""
    tournaments = Tournament.objects.filter(
        tournament_type=TournamentType.CHAMPIONS_LEAGUE
    ).prefetch_related("allowed_categories")
    tournaments = order_with_cancelled_last(tournaments, "-start_date")
    return render(
        request, "tournaments/champions_league.html", {"tournaments": tournaments}
    )


@login_required_with_message(
    "Детали матча доступны только для зарегистрированных пользователей."
)
def match_detail(request, pk):
    """Match detail page. Только для авторизованных пользователей."""
    match = get_object_or_404(
        Match.objects.select_related(
            "player1__user",
            "player2__user",
            "winner__user",
            "tournament",
            "tournament__club",
            "court",
            "team1__player1__user",
            "team1__player2__user",
            "team2__player1__user",
            "team2__player2__user",
            "sparring_response__sparring_request",
        ).prefetch_related("tournament__allowed_categories"),
        pk=pk,
    )
    from django.http import Http404

    from .retroactive import is_draft_retroactive_tournament

    if is_draft_retroactive_tournament(match.tournament) and not _can_manage_tournament(
        request, match.tournament
    ):
        raise Http404("Матч недоступен до завершения турнира.")
    # Сезонные очки за матч: проигравший получает очки при вылете (FAN/Olympic)
    season_points_p1 = None
    season_points_p2 = None
    show_season_pts = (
        match.tournament_id
        and (_is_fan(match.tournament) or _is_olympic(match.tournament))
        and match.status in (Match.MatchStatus.COMPLETED, Match.MatchStatus.WALKOVER)
    )
    if show_season_pts:
        p1_for_result = match.team1.player1 if match.team1_id else match.player1
        p2_for_result = match.team2.player1 if match.team2_id else match.player2
        # Оба игрока могут иметь TournamentPlayerResult: проигравший — при вылете,
        # победитель финала — при завершении турнира (fan_points_winner)
        if p1_for_result:
            r1 = TournamentPlayerResult.objects.filter(
                tournament=match.tournament, player=p1_for_result
            ).first()
            season_points_p1 = r1.fan_points if r1 else 0
        if p2_for_result:
            r2 = TournamentPlayerResult.objects.filter(
                tournament=match.tournament, player=p2_for_result
            ).first()
            season_points_p2 = r2.fan_points if r2 else 0

    player = getattr(request.user, "player", None)
    fallback_url = reverse("my_matches")
    if match.tournament_id:
        fallback_url = reverse(
            "tournament_detail", kwargs={"slug": match.tournament.slug}
        )
    next_url = _get_safe_next_url(request, fallback_url)
    pending_proposals = list(
        match.result_proposals.filter(
            status=Match.ProposalStatus.PENDING
        ).select_related("proposer")
    )
    from .sparring_deadlines import can_extend_sparring_deadline

    can_view_match_actions = bool(player and player in _match_participants(match))
    result_order_blocker = (
        find_blocking_earlier_tournament_match(match, player)
        if player and can_view_match_actions
        else None
    )
    result_order_block_message = (
        format_tournament_match_order_block_message(result_order_blocker, player)
        if result_order_blocker and player
        else ""
    )
    can_submit_result = bool(
        can_view_match_actions
        and match.status
        not in (
            Match.MatchStatus.COMPLETED,
            Match.MatchStatus.WALKOVER,
            Match.MatchStatus.CANCELLED,
        )
        and not pending_proposals
        and not result_order_blocker
    )

    # Соперники для блока контактов (только для участников матча)
    opponents: list = []
    if player and can_view_match_actions:
        from apps.tournaments.utils import get_match_opponents_for_player

        opponents = get_match_opponents_for_player(match, player)

    return render(
        request,
        "tournaments/match_detail.html",
        {
            "match": match,
            "player": player,
            "pending_proposals": pending_proposals,
            "can_view_match_actions": can_view_match_actions,
            "can_submit_result": can_submit_result,
            "can_extend_deadline": can_extend_sparring_deadline(match, player),
            "deadline_extension_used": bool(
                player
                and match.is_sparring()
                and SparringDeadlineExtension.objects.filter(
                    match=match, player=player
                ).exists()
            ),
            "result_order_block_message": result_order_block_message,
            "next_url": next_url,
            "is_fan": _is_fan(match.tournament),
            "is_olympic": _is_olympic(match.tournament),
            "season_points_player1": season_points_p1,
            "season_points_player2": season_points_p2,
            "opponents": opponents,
            **_get_club_panel_context_for_tournament(request, match.tournament),
            **(
                _get_photo_upload_prompt_context(request, match.tournament)
                if match.tournament_id
                else {}
            ),
        },
    )


@login_required
@require_POST
def extend_sparring_match_deadline(request: HttpRequest, pk: int) -> HttpResponse:
    """Продлить спарринговый матч на неделю от имени участника."""
    from django.core.exceptions import ValidationError

    from .sparring_deadlines import extend_sparring_deadline

    get_object_or_404(Match, pk=pk, match_type=Match.MatchType.SPARRING)
    try:
        extend_sparring_deadline(pk, getattr(request.user, "player", None))
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
    else:
        messages.success(request, "Дедлайн матча продлён на одну неделю.")
    return redirect("match_detail", pk=pk)


_MY_MATCHES_ACTIVE_STATUSES = (
    Match.MatchStatus.SCHEDULED,
    Match.MatchStatus.IN_PROGRESS,
)


def _get_sparring_city(match: Match) -> str:
    """Возвращает город спарринга из связанной заявки, если он указан."""
    if not match.sparring_response_id or match.sparring_response is None:
        return ""
    sparring_request = getattr(match.sparring_response, "sparring_request", None)
    if sparring_request is None:
        return ""
    return (getattr(sparring_request, "city", "") or "").strip()


def _match_contains_query(match: Match, query_lower: str) -> bool:
    """Проверяет, подходит ли матч под поисковый запрос по турниру, городу или игрокам."""
    haystack_parts: list[str] = [
        match.get_player1_display(),
        match.get_player2_display(),
        match.round_name or "",
    ]
    if match.tournament_id and match.tournament is not None:
        haystack_parts.append(match.tournament.name or "")
        haystack_parts.append(match.tournament.city or "")
    if match.match_type == Match.MatchType.SPARRING:
        haystack_parts.append("спарринг личные встречи")
        sparring_city = _get_sparring_city(match)
        if sparring_city:
            haystack_parts.append(sparring_city)
    haystack = " ".join(part for part in haystack_parts if part).lower()
    return query_lower in haystack


def _player_is_on_side(match: Match, player: Player, *, side: int) -> bool:
    """Определяет, участвует ли текущий игрок на стороне 1 или 2 матча."""
    if side == 1:
        if match.player1_id == player.id or match.partner1_id == player.id:
            return True
        if match.team1_id and match.team1 is not None:
            return player.id in (match.team1.player1_id, match.team1.player2_id)
        return False
    if match.player2_id == player.id or match.partner2_id == player.id:
        return True
    if match.team2_id and match.team2 is not None:
        return player.id in (match.team2.player1_id, match.team2.player2_id)
    return False


def _enrich_my_matches_for_display(
    matches: list[Match],
    player: Player,
    *,
    is_authenticated: bool,
) -> None:
    """Обогащает список матчей заявками на счёт, флагами порядка и статусом оценки."""
    if not matches:
        return

    proposals = MatchResultProposal.objects.filter(
        match__in=matches,
        status=Match.ProposalStatus.PENDING,
    ).select_related("proposer", "match")
    pending_by_match: dict[int, list[MatchResultProposal]] = {}
    for proposal in proposals:
        pending_by_match.setdefault(proposal.match_id, []).append(proposal)

    tournament_matches = [
        m for m in matches if m.match_type == Match.MatchType.TOURNAMENT
    ]
    if tournament_matches:
        attach_tournament_result_order_flags(tournament_matches, player)

    get_match_rating_status: Callable[[Match, Player], dict[str, Any]] | None
    try:
        from apps.player_ratings.services import (
            get_match_rating_status as _get_match_rating_status,
        )

        get_match_rating_status = _get_match_rating_status
    except Exception:
        get_match_rating_status = None

    for m in matches:
        pending = pending_by_match.get(m.id, [])
        m.pending_proposals = pending
        m.has_pending = bool(pending)
        m.has_incoming_proposal = any(p.proposer_id != player.id for p in pending)
        m.is_player_side1 = _player_is_on_side(m, player, side=1)
        m.is_player_side2 = _player_is_on_side(m, player, side=2)
        m.sparring_city = (
            _get_sparring_city(m) if m.match_type == Match.MatchType.SPARRING else ""
        )
        if m.match_type != Match.MatchType.TOURNAMENT:
            m.result_order_blocked_by = None
            m.result_order_block_message = ""
        if (
            get_match_rating_status is not None
            and is_authenticated
            and m.status in (Match.MatchStatus.COMPLETED, Match.MatchStatus.WALKOVER)
        ):
            m.rating_status = get_match_rating_status(m, player)
        else:
            m.rating_status = None


def _build_my_matches_url(
    base_url: str,
    *,
    kind: str = "",
    status: str = "",
    search_query: str = "",
    tournament_slug: str = "",
) -> str:
    """Формирует URL страницы «Мои матчи» с непустыми параметрами фильтрации."""
    params: dict[str, str] = {}
    if tournament_slug:
        params["tournament"] = tournament_slug
    if kind:
        params["kind"] = kind
    if status:
        params["status"] = status
    if search_query:
        params["q"] = search_query
    if not params:
        return base_url
    return f"{base_url}?{urlencode(params)}"


@login_required
def my_matches(request: HttpRequest) -> HttpResponse:
    """Страница «Мои матчи»: все матчи игрока, сгруппированные по турнирам и спаррингам."""
    player = getattr(request.user, "player", None)
    if player is None:
        player = Player.objects.create(user=request.user)

    tournament_slug = (request.GET.get("tournament") or "").strip()
    is_sparring_param = request.GET.get("sparring") == "1"
    search_query = (request.GET.get("q") or "").strip()
    kind_filter = (request.GET.get("kind") or "").strip()
    if is_sparring_param and not kind_filter:
        kind_filter = "sparring"
    if kind_filter not in ("", "tournaments", "sparring"):
        kind_filter = ""

    status_filter = (request.GET.get("status") or "").strip()
    if status_filter not in ("", "active", "completed"):
        status_filter = ""

    base_q = (
        models.Q(player1=player)
        | models.Q(player2=player)
        | models.Q(partner1=player)
        | models.Q(partner2=player)
        | models.Q(team1__player1=player)
        | models.Q(team1__player2=player)
        | models.Q(team2__player1=player)
        | models.Q(team2__player2=player)
    )
    select_fields = (
        "player1__user",
        "player2__user",
        "partner1__user",
        "partner2__user",
        "tournament",
        "team1__player1__user",
        "team1__player2__user",
        "team2__player1__user",
        "team2__player2__user",
        "sparring_response__sparring_request",
    )

    from .retroactive import exclude_draft_retroactive_matches

    all_tournament_matches = list(
        order_player_matches_for_display(
            exclude_draft_retroactive_matches(
                Match.objects.filter(
                    base_q,
                    match_type=Match.MatchType.TOURNAMENT,
                    tournament__isnull=False,
                    tournament__club__isnull=True,
                )
            ).select_related(*select_fields)
        )
    )
    all_sparring_matches = list(
        order_player_matches_for_display(
            Match.objects.filter(
                base_q,
                match_type=Match.MatchType.SPARRING,
            ).select_related(*select_fields)
        )
    )

    total_tournament_matches = len(all_tournament_matches)
    total_sparring_matches = len(all_sparring_matches)
    total_all_matches = total_tournament_matches + total_sparring_matches
    total_active_matches = sum(
        1
        for m in all_tournament_matches + all_sparring_matches
        if m.status in _MY_MATCHES_ACTIVE_STATUSES
    )
    total_completed_matches = total_all_matches - total_active_matches

    current_tournament: Tournament | None = None
    filtered_tournament_matches = all_tournament_matches
    filtered_sparring_matches = all_sparring_matches

    if tournament_slug:
        current_tournament = Tournament.objects.filter(
            slug=tournament_slug,
            club__isnull=True,
        ).first()
        filtered_tournament_matches = [
            m
            for m in filtered_tournament_matches
            if m.tournament is not None and m.tournament.slug == tournament_slug
        ]
        filtered_sparring_matches = []
    elif kind_filter == "tournaments":
        filtered_sparring_matches = []
    elif kind_filter == "sparring":
        filtered_tournament_matches = []

    status_scope_matches = filtered_tournament_matches + filtered_sparring_matches
    status_scope_total = len(status_scope_matches)
    status_scope_active = sum(
        1 for m in status_scope_matches if m.status in _MY_MATCHES_ACTIVE_STATUSES
    )
    status_scope_completed = status_scope_total - status_scope_active

    if status_filter == "active":
        filtered_tournament_matches = [
            m
            for m in filtered_tournament_matches
            if m.status in _MY_MATCHES_ACTIVE_STATUSES
        ]
        filtered_sparring_matches = [
            m
            for m in filtered_sparring_matches
            if m.status in _MY_MATCHES_ACTIVE_STATUSES
        ]
    elif status_filter == "completed":
        filtered_tournament_matches = [
            m
            for m in filtered_tournament_matches
            if m.status not in _MY_MATCHES_ACTIVE_STATUSES
        ]
        filtered_sparring_matches = [
            m
            for m in filtered_sparring_matches
            if m.status not in _MY_MATCHES_ACTIVE_STATUSES
        ]

    if search_query:
        query_lower = search_query.lower()
        filtered_tournament_matches = [
            m
            for m in filtered_tournament_matches
            if _match_contains_query(m, query_lower)
        ]
        filtered_sparring_matches = [
            m
            for m in filtered_sparring_matches
            if _match_contains_query(m, query_lower)
        ]

    visible_matches = filtered_tournament_matches + filtered_sparring_matches
    _enrich_my_matches_for_display(
        visible_matches,
        player,
        is_authenticated=request.user.is_authenticated,
    )

    matches_by_tournament_id: dict[int, list[Match]] = defaultdict(list)
    tournaments_by_id: dict[int, Tournament] = {}
    for m in filtered_tournament_matches:
        if m.tournament_id is None or m.tournament is None:
            continue
        tournaments_by_id[m.tournament_id] = m.tournament
        matches_by_tournament_id[m.tournament_id].append(m)

    tournament_groups: list[dict[str, object]] = []
    for t_id, group_matches in matches_by_tournament_id.items():
        tournament_obj = tournaments_by_id[t_id]
        active_matches = [
            m for m in group_matches if m.status in _MY_MATCHES_ACTIVE_STATUSES
        ]
        deadlines = [m.deadline for m in active_matches if m.deadline is not None]
        tournament_groups.append(
            {
                "tournament": tournament_obj,
                "matches": group_matches,
                "total_count": len(group_matches),
                "active_count": len(active_matches),
                "pending_count": sum(
                    1 for m in group_matches if m.has_incoming_proposal
                ),
                "nearest_deadline": min(deadlines) if deadlines else None,
            }
        )

    tournament_groups.sort(
        key=lambda grp: (
            0 if cast(int, grp["active_count"]) > 0 else 1,
            (
                1
                if cast(Tournament, grp["tournament"]).status
                == TournamentStatus.CANCELLED
                else 0
            ),
            (
                -(cast(Tournament, grp["tournament"]).start_date.toordinal())
                if cast(Tournament, grp["tournament"]).start_date
                else 0
            ),
            -cast(Tournament, grp["tournament"]).pk,
        )
    )

    sparring_section = {
        "matches": filtered_sparring_matches,
        "total_count": len(filtered_sparring_matches),
        "active_count": sum(
            1
            for m in filtered_sparring_matches
            if m.status in _MY_MATCHES_ACTIVE_STATUSES
        ),
        "pending_count": sum(
            1 for m in filtered_sparring_matches if m.has_incoming_proposal
        ),
    }

    base_url = reverse("my_matches")
    kind_tabs = [
        {
            "key": "",
            "label": "Все",
            "count": total_all_matches,
            "active": not kind_filter and not tournament_slug,
            "url": _build_my_matches_url(
                base_url,
                kind="",
                status=status_filter,
                search_query=search_query,
            ),
        },
        {
            "key": "tournaments",
            "label": "Турниры",
            "count": total_tournament_matches,
            "active": kind_filter == "tournaments" or bool(tournament_slug),
            "url": _build_my_matches_url(
                base_url,
                kind="tournaments",
                status=status_filter,
                search_query=search_query,
            ),
        },
        {
            "key": "sparring",
            "label": "Спарринги",
            "count": total_sparring_matches,
            "active": kind_filter == "sparring" and not tournament_slug,
            "url": _build_my_matches_url(
                base_url,
                kind="sparring",
                status=status_filter,
                search_query=search_query,
            ),
        },
    ]
    status_tabs = [
        {
            "key": "",
            "label": "Все",
            "count": status_scope_total,
            "active": not status_filter,
            "url": _build_my_matches_url(
                base_url,
                kind=kind_filter,
                status="",
                search_query=search_query,
                tournament_slug=tournament_slug,
            ),
        },
        {
            "key": "active",
            "label": "Предстоящие",
            "count": status_scope_active,
            "active": status_filter == "active",
            "url": _build_my_matches_url(
                base_url,
                kind=kind_filter,
                status="active",
                search_query=search_query,
                tournament_slug=tournament_slug,
            ),
        },
        {
            "key": "completed",
            "label": "Завершённые",
            "count": status_scope_completed,
            "active": status_filter == "completed",
            "url": _build_my_matches_url(
                base_url,
                kind=kind_filter,
                status="completed",
                search_query=search_query,
                tournament_slug=tournament_slug,
            ),
        },
    ]

    has_active_filters = bool(
        search_query or kind_filter or status_filter or tournament_slug
    )

    return render(
        request,
        "tournaments/my_matches.html",
        {
            "player": player,
            "current_tournament": current_tournament,
            "tournament_slug": tournament_slug,
            "tournament_groups": tournament_groups,
            "sparring_section": sparring_section,
            "matches": visible_matches,
            "total_all_matches": total_all_matches,
            "total_active_matches": total_active_matches,
            "total_completed_matches": total_completed_matches,
            "total_tournament_matches": total_tournament_matches,
            "total_sparring_matches": total_sparring_matches,
            "visible_matches_count": len(visible_matches),
            "has_any_visible_matches": bool(visible_matches),
            "has_active_filters": has_active_filters,
            "search_query": search_query,
            "kind_filter": kind_filter,
            "status_filter": status_filter,
            "kind_tabs": kind_tabs,
            "status_tabs": status_tabs,
            "reset_url": base_url,
        },
    )


@login_required
def my_sparring_matches(request: HttpRequest) -> HttpResponse:
    """Перенаправляет устаревший адрес личных встреч в раздел «Мои матчи» с фильтром спаррингов."""
    return redirect(f"{reverse('my_matches')}?kind=sparring")


@login_required
def propose_result(request, pk):
    """Сразу применить результат участника с единственным уведомлением всем сторонам."""
    fallback_url = reverse("my_matches")

    match = get_object_or_404(
        Match.objects.select_related(
            "team1__player1__user",
            "team1__player2__user",
            "team2__player1__user",
            "team2__player2__user",
            "player1",
            "player2",
        ),
        pk=pk,
    )
    if match.status == Match.MatchStatus.CANCELLED:
        messages.info(request, "Матч отменён, внесение счёта недоступно.")
        return redirect(_get_safe_next_url(request, fallback_url))
    if match.status in (Match.MatchStatus.COMPLETED, Match.MatchStatus.WALKOVER):
        messages.info(request, "Матч уже завершён.")
        return redirect(_get_safe_next_url(request, fallback_url))

    if request.method != "POST":
        return redirect(_get_safe_next_url(request, fallback_url))
    player = getattr(request.user, "player", None)
    if player is None:
        messages.error(request, "Создайте профиль игрока, чтобы предложить результат.")
        return redirect("profile_edit")

    if player not in _match_participants(match):
        messages.error(request, "Вы не участвуете в этом матче.")
        return redirect(_get_safe_next_url(request, fallback_url))

    if match.tournament_id:
        from .withdraw import is_player_withdrawn

        if is_player_withdrawn(match.tournament, player):
            messages.error(
                request,
                "Вы сняты с турнира и не можете вносить результаты матчей.",
            )
            return redirect(_get_safe_next_url(request, fallback_url))

    if match.result_proposals.filter(status=Match.ProposalStatus.PENDING).exists():
        messages.info(
            request,
            "По этому матчу уже внесён результат.",
        )
        return redirect(_get_safe_next_url(request, fallback_url))

    blocking_match = find_blocking_earlier_tournament_match(match, player)
    if blocking_match:
        messages.error(
            request,
            format_tournament_match_order_block_message(blocking_match, player),
        )
        return redirect(_get_safe_next_url(request, fallback_url))

    result = request.POST.get("result") or Match.ResultChoice.WIN
    allow_nonstandard = request.POST.get("nonstandard") == "on"
    if result in ("nonstandard_win", "nonstandard_loss"):
        allow_nonstandard = True
        result = (
            Match.ResultChoice.WIN
            if result == "nonstandard_win"
            else Match.ResultChoice.LOSS
        )

    def _to_int(value: str | None) -> int | None:
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    score_fields = {
        "player1_set1": _to_int(request.POST.get("p1s1")),
        "player1_set2": _to_int(request.POST.get("p1s2")),
        "player1_set3": _to_int(request.POST.get("p1s3")),
        "player2_set1": _to_int(request.POST.get("p2s1")),
        "player2_set2": _to_int(request.POST.get("p2s2")),
        "player2_set3": _to_int(request.POST.get("p2s3")),
    }

    try:
        submit_match_result(
            match.pk,
            player,
            result=result,
            player1_set1=score_fields["player1_set1"],
            player1_set2=score_fields["player1_set2"],
            player1_set3=score_fields["player1_set3"],
            player2_set1=score_fields["player2_set1"],
            player2_set2=score_fields["player2_set2"],
            player2_set3=score_fields["player2_set3"],
            allow_nonstandard=allow_nonstandard,
            explicit_result=result,
        )
    except ProposalValidationError as exc:
        messages.error(request, str(exc))
        return redirect(_get_safe_next_url(request, fallback_url))

    messages.success(request, "Результат сохранён. Матч завершён.")
    return redirect(_get_safe_next_url(request, fallback_url))


@login_required
def confirm_proposal(request, pk):
    """Обработать старую заявку соперником с повторной проверкой под блокировкой."""
    fallback_url = reverse("my_matches")

    proposal = get_object_or_404(
        MatchResultProposal.objects.select_related(
            "match__player1",
            "match__player2",
            "proposer",
            "match__team1__player1",
            "match__team1__player2",
            "match__team2__player1",
            "match__team2__player2",
        ),
        pk=pk,
    )

    if request.method != "POST":
        return redirect(_get_safe_next_url(request, fallback_url))

    match = proposal.match
    player = getattr(request.user, "player", None)
    if player is None or player not in _match_participants(match):
        messages.error(request, "Вы не участвуете в этом матче.")
        return redirect(_get_safe_next_url(request, fallback_url))

    if match.status == Match.MatchStatus.CANCELLED:
        messages.info(request, "Матч отменён.")
        return redirect(_get_safe_next_url(request, fallback_url))
    if match.status in (Match.MatchStatus.COMPLETED, Match.MatchStatus.WALKOVER):
        messages.info(request, "Матч уже завершён.")
        return redirect(_get_safe_next_url(request, fallback_url))

    if proposal.status != Match.ProposalStatus.PENDING:
        messages.info(request, "Этот результат уже обработан.")
        return redirect(_get_safe_next_url(request, fallback_url))

    if proposal.proposer == player:
        messages.error(request, "Вы не можете подтверждать свой же запрос.")
        return redirect(_get_safe_next_url(request, fallback_url))

    opponent_users = get_match_opponent_users(match, proposal.proposer)
    if request.user not in opponent_users:
        messages.error(
            request,
            "Подтвердить результат может только соперник (в парной игре — игрок противоположной команды).",
        )
        return redirect(_get_safe_next_url(request, fallback_url))

    action = request.POST.get("action")
    if action not in ("accept", "reject"):
        messages.error(request, "Выберите подтверждение или отклонение результата.")
        return redirect(_get_safe_next_url(request, fallback_url))
    try:
        resolve_result_proposal(proposal.pk, player, accept=action == "accept")
    except ProposalValidationError as exc:
        messages.info(request, str(exc))
        return redirect(_get_safe_next_url(request, fallback_url))
    if action == "accept":
        messages.success(request, "Результат применён.")
    else:
        messages.info(request, "Результат отклонён. Введите свой результат матча.")

    return redirect(_get_safe_next_url(request, fallback_url))


def _tournament_requires_entry_payment(tournament) -> bool:
    """Турнир с вступительным взносом: при регистрации возможна оплата взноса (если нет подписки/лимита)."""
    fee = getattr(tournament, "entry_fee", None) or 0
    return bool(fee and float(fee) > 0)


# Сообщение для редиректа на страницу «оплатить взнос или оформить подписку»
REGISTER_PAY_OR_SUBSCRIBE_MSG = (
    "Для регистрации оплатите вступительный взнос или оформите подписку."
)
REGISTER_PAY_CLUB_ENTRY_FEE_MSG = (
    "Для регистрации на турнир клуба нужно оплатить вступительный взнос."
)
REGISTER_CLUB_MEMBERSHIP_REQUIRED_MSG = (
    "Чтобы записаться на турнир клуба, вступите в клуб организатора."
)


def _tournament_does_not_consume_subscription_limit(tournament) -> bool:
    """Турниры, которые не должны списывать глобальный лимит регистраций."""
    return bool(
        tournament.club_id
        or tournament.is_one_day
        or (
            _tournament_requires_entry_payment(tournament)
            and not tournament_allows_postpayment_registration(tournament)
        )
    )


def _build_tournament_payment_redirect(
    tournament: Tournament,
    *,
    next_url: str = "",
    request: HttpRequest | None = None,
) -> HttpResponseRedirect:
    """Формирует redirect на оплату вступительного взноса турнира."""
    if request is not None:
        queue_metrika_goal(
            request,
            TOURNAMENT_PAYMENT_STARTED,
            tournament_goal_params(tournament),
        )
    params = {"type": "tournament", "id": tournament.id}
    if next_url:
        params["next"] = next_url
    return redirect(f"{reverse('payment_preview')}?{urlencode(params)}")


def _check_club_fee_access(user, tournament):
    """Проверяет, не заблокирован ли доступ к турниру из-за неоплаченного взноса."""
    tournament_member = _get_tournament_club_member(user, tournament)
    if not tournament_member:
        return True, None

    fee = (
        ClubMembershipFee.objects.filter(
            club_id=tournament.club_id,
            is_active=True,
            restrict_tournament_access=True,
        )
        .order_by("-id")
        .first()
    )
    if not fee:
        return True, None

    fee_status = get_fee_status_for_member(tournament_member.club, tournament_member)
    if fee_status == "paid" or fee_status is None:
        return True, None

    return (
        False,
        "Регистрация на турниры клуба недоступна до оплаты членского взноса за текущий период.",
    )


def _redirect_if_padel_entry_missing(
    request: HttpRequest, err: str | None
) -> HttpResponseRedirect | None:
    """Если отказ из-за незаданного падела — отправить на страницу уровня.

    Args:
        request: Текущий HTTP-запрос.
        err: Текст ошибки допуска.

    Returns:
        HttpResponseRedirect | None: Редирект на ``padel_strength`` или None.
    """
    from apps.users.sport_rating import (
        PADEL_ENTRY_REQUIRED_MSG,
        redirect_to_padel_strength,
    )

    if err == PADEL_ENTRY_REQUIRED_MSG:
        return redirect_to_padel_strength(request)
    return None


def _check_tournament_registration_eligibility(
    request: HttpRequest, tournament: Tournament, player: Player
) -> tuple[bool, str | None]:
    """Проверка подписки, категории и лимитов для регистрации. Возвращает (ok, error_message)."""
    user = getattr(request, "user", None)
    if user is None:
        return False, "Требуется авторизация."
    from apps.users.onboarding import STRENGTH_REQUIRED, tennis_strength_set

    if tournament.sport != "padel" and not tennis_strength_set(player):
        return False, STRENGTH_REQUIRED
    if not (user.is_staff or user.is_superuser) and not user.email_verified:
        return False, "Подтвердите email для участия в турнире."

    is_admin = user.is_superuser or user.is_staff

    if (
        tournament.gender not in ("mixed", "open")
        and player.gender != tournament.gender
    ):
        gender_text = "мужской" if tournament.gender == "male" else "женский"
        return False, f"Этот турнир только для {gender_text} категории."

    # Проверка категорий применяется ко ВСЕМ, включая администраторов
    allowed_categories = list(
        tournament.allowed_categories.values_list("category", flat=True)
    )
    if not allowed_categories:
        return (
            False,
            "В турнире не указаны допустимые категории участников. Обратитесь к организатору.",
        )
    from apps.users.sport_rating import PADEL_ENTRY_REQUIRED_MSG, skill_level_for

    player_skill = skill_level_for(player, tournament.sport)
    if player_skill is None:
        return False, PADEL_ENTRY_REQUIRED_MSG
    if player_skill not in allowed_categories:
        from apps.users.models import SkillLevel

        allowed_labels = [str(SkillLevel(c).label) for c in allowed_categories]
        player_label = SkillLevel(player_skill).label
        return (
            False,
            f"Регистрация на этот турнир разрешена только для категорий: {', '.join(allowed_labels)}. "
            f"Ваша категория «{player_label}» не входит в список. "
            "Если ваш уровень изменился, пройдите тест уровня силы или обратитесь в поддержку.",
        )

    # Администраторы обходят проверку подписки и лимитов
    if is_admin:
        return True, None

    if tournament.club_id and not tournament.is_open_interclub:
        if not _get_tournament_club_member(user, tournament):
            return False, REGISTER_CLUB_MEMBERSHIP_REQUIRED_MSG

    can_access_by_fee, fee_error = _check_club_fee_access(user, tournament)
    if not can_access_by_fee:
        return False, fee_error

    tournament_member = _get_tournament_club_member(user, tournament)
    if tournament_member:
        club_eligibility = check_club_tournament_registration_eligibility(
            tournament_member,
            tournament,
        )
        if club_eligibility.mode == RegistrationMode.BLOCKED:
            return False, club_eligibility.message
    try:
        get_registration_payment_options(tournament, cast(User, user))
    except RegistrationPaymentError as exc:
        return False, str(exc)
    return True, None


def _check_user_can_register_for_tournament(
    user: User, tournament: Tournament
) -> tuple[bool, str | None]:
    """Проверка возможности регистрации пользователя (для партнёра)."""

    r = HttpRequest()
    r.user = user
    p: Player | None
    try:
        p = user.player
    except Exception:
        p = Player.objects.filter(user=user).first()
    if not p:
        return False, "У пользователя нет профиля игрока."
    return _check_tournament_registration_eligibility(r, tournament, p)


@transaction.atomic
def _save_tournament_registration(
    tournament: Tournament,
    player: Player,
    payment_method: str | None,
    *,
    partner: Player | None = None,
    partner_payment_method: str | None = None,
    team: TournamentTeam | None = None,
) -> RegistrationPaymentMethod:
    """Проверить обоих игроков до списаний и атомарно сохранить регистрацию и взносы."""
    tournament = Tournament.objects.select_for_update().get(pk=tournament.pk)
    closed_reason = get_registration_closed_reason(tournament)
    if closed_reason:
        raise RegistrationPaymentError(closed_reason)
    players = [player] if partner is None else [player, partner]
    lock_registration_payment_users(tournament, [item.user for item in players])
    locked_players = {
        item.pk: item
        for item in Player.objects.select_for_update()
        .filter(pk__in=[item.pk for item in players])
        .order_by("pk")
    }
    # Пользователи перечитываются после блокировки: старый объект запроса не
    # должен обходить изменившиеся права, допуск или остатки баланса.
    from django.contrib.auth import get_user_model

    for item in locked_players.values():
        item.user = get_user_model().objects.get(pk=item.user_id)
        if user_is_registered(tournament, item.user):
            raise RegistrationPaymentError(
                f"{item} уже зарегистрирован в этом турнире."
            )
        ok, error = _check_user_can_register_for_tournament(item.user, tournament)
        if not ok:
            raise RegistrationPaymentError(error or "Регистрация недоступна.")
    player = locked_players[player.pk]
    partner = locked_players[partner.pk] if partner is not None else None
    if partner is not None and partner.pk == player.pk:
        raise RegistrationPaymentError("Нельзя добавить себя в пару.")
    if (
        partner is not None
        and tournament.club_id
        and not _get_tournament_club_member(partner.user, tournament)
    ):
        raise RegistrationPaymentError(
            "Для клубного турнира можно выбрать партнёра только из активных участников клуба."
        )
    if team is not None:
        team = (
            TournamentTeam.objects.select_for_update()
            .filter(pk=team.pk, tournament=tournament, player2__isnull=True)
            .first()
        )
        if team is None:
            raise RegistrationPaymentError("Команда не найдена или уже укомплектована.")
    other_player = partner if partner is not None else (team.player1 if team else None)
    if other_player is not None and tournament.is_mixed_doubles():
        if not player.gender or not other_player.gender:
            raise RegistrationPaymentError(
                "Для участия в микст-турнире необходимо указать пол в профиле (у вас и у партнёра)."
            )
        if player.gender == other_player.gender:
            raise RegistrationPaymentError(
                "Это микст-турнир. В команде должны быть мужчина и женщина. Выберите партнёра противоположного пола."
            )
    method = resolve_registration_payment_method(
        tournament, player.user, payment_method
    )
    partner_method = (
        resolve_registration_payment_method(
            tournament, partner.user, partner_payment_method
        )
        if partner is not None
        else None
    )
    if method == RegistrationPaymentMethod.ONLINE:
        return method
    if partner_method == RegistrationPaymentMethod.ONLINE:
        raise RegistrationPaymentError(
            "Партнёру нужно сначала оплатить взнос со своей страницы турнира. "
            "Или зарегистрируйтесь без партнёра: он сможет присоединиться после оплаты."
        )
    apply_registration_payment(tournament, player.user, method)
    if partner is not None and partner_method is not None:
        apply_registration_payment(tournament, partner.user, partner_method)
    if not tournament.is_doubles():
        tournament.participants.add(player)
    elif team is not None:
        team.player2 = player
        team.save(update_fields=["player2"])
    else:
        TournamentTeam.objects.create(
            tournament=tournament, player1=player, player2=partner
        )
    return method


def _notify_registration_success(
    request: HttpRequest, tournament: Tournament, users: list[User]
) -> None:
    """Отправить уведомления только после успешного сохранения всей регистрации."""
    queue_metrika_goal(
        request, TOURNAMENT_REGISTRATION_SUCCESS, tournament_goal_params(tournament)
    )
    try:
        from apps.core.telegram_notify import notify_tournament_registration
        from apps.telegram_bot import notifications as tg

        for user in users:
            notify_tournament_registration(user, tournament)
            tg.notify_tournament_registered(user, tournament)
    except Exception:
        log.exception(
            "Не удалось отправить уведомление о регистрации в {}", tournament.pk
        )


def _render_registration_payment_choice(
    request: HttpRequest, tournament: Tournament, *, error: str = ""
) -> HttpResponse:
    """Показать способы без бронирования места и сохранить понятную ошибку формы."""
    context = {
        "tournament": tournament,
        "payment_options": get_registration_payment_options(
            tournament, cast(User, request.user)
        ),
        "selected_payment_method": request.POST.get("payment_method", ""),
        "payment_error": error,
    }
    context.update(_get_club_panel_context_for_tournament(request, tournament))
    return render(
        request, "tournaments/register.html", context, status=400 if error else 200
    )


def _is_player_registered_in_doubles(tournament, player):
    """Проверка: зарегистрирован ли игрок в парном турнире (в любой команде)."""
    return tournament.teams.filter(Q(player1=player) | Q(player2=player)).exists()


def _ensure_doubles_participants_have_teams(tournament):
    """
    Для парного турнира: у каждого участника из M2M participants должна быть команда.
    Участники, добавленные через админку в participants, получают solo-команду (player2=null),
    чтобы отображаться в GUI и в форме «Составить пару».
    """
    if not tournament.is_doubles():
        return
    for player in tournament.participants.all():
        if not tournament.teams.filter(Q(player1=player) | Q(player2=player)).exists():
            TournamentTeam.objects.get_or_create(
                tournament=tournament,
                player1=player,
                defaults={},
            )


def _remove_duplicate_doubles_teams(tournament):
    """
    Удалить дубликаты полных команд: одна пара игроков (A, B) — одна команда.
    Оставляем команду с меньшим pk, остальные с той же парой удаляем.
    """
    if not tournament.is_doubles():
        return
    full_teams = list(
        tournament.teams.filter(player2__isnull=False).values_list(
            "pk", "player1_id", "player2_id"
        )
    )
    seen_pairs = set()
    for pk, p1, p2 in full_teams:
        key = (min(p1, p2), max(p1, p2))
        if key in seen_pairs:
            TournamentTeam.objects.filter(pk=pk).delete()
        else:
            seen_pairs.add(key)


def _remove_solo_teams_for_teamed_players(tournament):
    """
    Удалить solo-команды (ожидает партнёра) для игроков, которые уже в полной команде.
    Один игрок не может одновременно быть в полной команде и «ожидать партнёра».
    """
    if not tournament.is_doubles():
        return
    players_in_full_teams = set(
        tournament.teams.filter(player2__isnull=False).values_list(
            "player1_id", flat=True
        )
    ) | set(
        tournament.teams.filter(player2__isnull=False).values_list(
            "player2_id", flat=True
        )
    )
    tournament.teams.filter(
        player2__isnull=True,
        player1_id__in=players_in_full_teams,
    ).delete()


def _get_tournament_club_member(
    user: AbstractBaseUser | AnonymousUser, tournament: Tournament
) -> ClubMember | None:
    """Возвращает активное членство пользователя в клубе-организаторе турнира.

    Args:
        user: Текущий пользователь.
        tournament: Турнир для проверки членства.

    Returns:
        ClubMember | None: Активное членство или None.
    """
    if not tournament.club_id or not user.is_authenticated:
        return None
    member = (
        ClubMember.objects.filter(
            club_id=tournament.club_id,
            user=user,
            status=ClubMemberStatus.ACTIVE,
        )
        .select_related("club")
        .first()
    )
    return cast(ClubMember | None, member)


@login_required
@require_filled_profile
def tournament_register(request: HttpRequest, slug: str) -> HttpResponse:
    """Показать выбор взноса на GET и зарегистрировать одиночного игрока на POST."""
    tournament = get_object_or_404(Tournament, slug=slug)
    player = getattr(request.user, "player", None)
    if player is None:
        player = Player.objects.create(user=request.user)
    if tournament.is_doubles():
        return redirect("tournament_register_doubles", slug=tournament.slug)
    if tournament.participants.filter(id=player.id).exists():
        messages.info(request, "Вы уже зарегистрированы на этот турнир.")
        return redirect("tournament_detail", slug=tournament.slug)
    closed_reason = get_registration_closed_reason(tournament)
    if closed_reason:
        messages.error(request, closed_reason)
        return redirect("tournament_detail", slug=tournament.slug)
    ok, err = _check_tournament_registration_eligibility(request, tournament, player)
    if not ok:
        padel_redirect = _redirect_if_padel_entry_missing(request, err)
        if padel_redirect is not None:
            return padel_redirect
        messages.error(request, err or "Регистрация недоступна.")
        if err == REGISTER_PAY_CLUB_ENTRY_FEE_MSG:
            return _build_tournament_payment_redirect(tournament, request=request)
        if err == REGISTER_PAY_OR_SUBSCRIBE_MSG:
            return redirect("tournament_register_required", slug=tournament.slug)
        if "подписк" in (err or ""):
            return redirect("pricing")
        return redirect("tournament_detail", slug=tournament.slug)

    options = get_registration_payment_options(tournament, cast(User, request.user))
    if request.method != "POST":
        if len(options) == 1 and options[0].value == RegistrationPaymentMethod.ONLINE:
            return _build_tournament_payment_redirect(tournament, request=request)
        return _render_registration_payment_choice(request, tournament)
    try:
        method = _save_tournament_registration(
            tournament, player, request.POST.get("payment_method")
        )
    except RegistrationPaymentError as exc:
        return _render_registration_payment_choice(request, tournament, error=str(exc))
    if method == RegistrationPaymentMethod.ONLINE:
        return _build_tournament_payment_redirect(tournament, request=request)
    _notify_registration_success(request, tournament, [cast(User, request.user)])
    if method == RegistrationPaymentMethod.ONSITE:
        messages.success(
            request, "Вы зарегистрированы. Взнос нужно передать организатору на корте."
        )
    elif method == RegistrationPaymentMethod.POSTPAYMENT:
        messages.success(
            request,
            "Вы зарегистрированы. Ссылка на оплату появится после открытия окна постоплаты.",
        )
    else:
        messages.success(request, "Вы зарегистрированы!")
    return redirect("tournament_detail", slug=tournament.slug)


@login_required
@require_filled_profile
def tournament_register_required(request, slug):
    """Страница выбора: оплатить вступительный взнос или оформить подписку (для многодневного турнира)."""
    tournament = get_object_or_404(Tournament, slug=slug)
    if tournament.is_one_day:
        return redirect("tournament_register", slug=slug)
    fee = (tournament.entry_fee or 0) if hasattr(tournament, "entry_fee") else 0
    from urllib.parse import urlencode

    from django.urls import reverse

    payment_url = (
        reverse("payment_preview")
        + "?"
        + urlencode({"type": "tournament", "id": tournament.id})
    )
    return render(
        request,
        "tournaments/register_required.html",
        {
            "tournament": tournament,
            "entry_fee": fee,
            "payment_url": payment_url,
        },
    )


@login_required
@require_filled_profile
def tournament_register_doubles(request: HttpRequest, slug: str) -> HttpResponse:
    """Регистрация на парный турнир: solo, с партнёром или присоединение к существующей паре."""

    tournament = get_object_or_404(Tournament, slug=slug)
    if not tournament.is_doubles():
        return redirect("tournament_register", slug=slug)

    player = getattr(request.user, "player", None)
    if player is None:
        player = Player.objects.create(user=request.user)

    closed_reason = get_registration_closed_reason(tournament)
    if closed_reason:
        messages.error(request, closed_reason)
        return redirect("tournament_detail", slug=slug)

    # "open" — любой пол (открытая категория), "mixed" — микст (для парных: М+Ж в команде)
    if tournament.gender not in ("mixed", "open"):
        if (tournament.gender == "male" and player.gender != "male") or (
            tournament.gender == "female" and player.gender != "female"
        ):
            gender_text = "мужской" if tournament.gender == "male" else "женский"
            messages.error(request, f"Этот турнир только для {gender_text} категории.")
            return redirect("tournament_detail", slug=slug)

    if _is_player_registered_in_doubles(tournament, player):
        messages.info(request, "Вы уже зарегистрированы на этот турнир.")
        return redirect("tournament_detail", slug=slug)

    if tournament.club_id and not tournament.is_open_interclub:
        if not _get_tournament_club_member(request.user, tournament):
            messages.error(request, REGISTER_CLUB_MEMBERSHIP_REQUIRED_MSG)
            return redirect("tournament_detail", slug=tournament.slug)

    ok, err = _check_tournament_registration_eligibility(request, tournament, player)
    if not ok:
        padel_redirect = _redirect_if_padel_entry_missing(request, err)
        if padel_redirect is not None:
            return padel_redirect
        messages.error(request, err or "Регистрация недоступна.")
        if err == REGISTER_PAY_CLUB_ENTRY_FEE_MSG:
            return _build_tournament_payment_redirect(
                tournament,
                next_url=request.build_absolute_uri(
                    reverse("tournament_register_doubles", kwargs={"slug": slug})
                ),
                request=request,
            )
        if err == REGISTER_PAY_OR_SUBSCRIBE_MSG:
            return redirect("tournament_register_required", slug=slug)
        if err and "подписк" in err:
            return redirect("pricing")
        return redirect("tournament_detail", slug=slug)

    payment_options = get_registration_payment_options(
        tournament, cast(User, request.user)
    )
    if (
        request.method == "GET"
        and len(payment_options) == 1
        and (payment_options[0].value == RegistrationPaymentMethod.ONLINE)
    ):
        return _build_tournament_payment_redirect(
            tournament,
            next_url=request.build_absolute_uri(
                reverse("tournament_register_doubles", kwargs={"slug": slug})
            ),
            request=request,
        )

    solo_teams = list(
        tournament.teams.filter(player2__isnull=True).select_related("player1__user")
    )

    # Для микст-турниров фильтруем команды по противоположному полу
    if tournament.is_mixed_doubles() and player.gender:
        solo_teams = [
            t
            for t in solo_teams
            if t.player1.gender and t.player1.gender != player.gender
        ]

    partner_search_results = []

    if request.method == "GET" and request.GET.get("q"):
        q = request.GET.get("q", "").strip()
        if q:
            from django.db.models import CharField, Q, Value
            from django.db.models.functions import Coalesce, Concat

            filters = (
                Q(user__first_name__icontains=q)
                | Q(user__last_name__icontains=q)
                | Q(user__email__icontains=q)
                | Q(user__phone__icontains=q)
                | Q(_full_name__icontains=q)
            )
            if str(q).isdigit():
                filters |= Q(id=int(q))

            partner_queryset = (
                Player.objects.filter(is_bye=False)
                .exclude(id=player.id)
                .annotate(
                    _full_name=Concat(
                        Coalesce("user__first_name", Value("")),
                        Value(" "),
                        Coalesce("user__last_name", Value("")),
                        output_field=CharField(),
                    )
                )
                .filter(filters)
            )
            if tournament.club_id:
                partner_queryset = partner_queryset.filter(
                    user__club_memberships__club=tournament.club,
                    user__club_memberships__status=ClubMemberStatus.ACTIVE,
                )

            all_results = list(
                partner_queryset.select_related("user")
                .distinct()
                .order_by("user__last_name", "user__first_name")[:10]
            )

            partner_search_results = all_results

            # Для микст-турниров фильтруем результаты поиска по противоположному полу
            if tournament.is_mixed_doubles():
                if not player.gender:
                    messages.warning(
                        request,
                        "Для участия в микст-турнире укажите свой пол в профиле.",
                    )
                    partner_search_results = []
                else:
                    # Фильтруем по противоположному полу
                    filtered_results = []
                    for p in all_results:
                        if not p.gender:
                            continue  # Пропускаем игроков без указанного пола
                        if p.gender != player.gender:
                            filtered_results.append(p)
                    partner_search_results = filtered_results

                    if not partner_search_results:
                        if all_results:
                            gender_text = (
                                "женщину" if player.gender == "male" else "мужчину"
                            )
                            messages.info(
                                request,
                                f"Найдено игроков: {len(all_results)}, но для микст-турнира нужен партнёр противоположного пола ({gender_text}).",
                            )
                        else:
                            messages.info(
                                request, f"По запросу «{q}» игроки не найдены."
                            )
            else:
                # Для обычных парных турниров показываем сообщение если ничего не найдено
                if not partner_search_results:
                    messages.info(
                        request,
                        f"По запросу «{q}» игроки не найдены. Попробуйте другой поиск.",
                    )

    # POST: обработка выбора
    if request.method == "POST":
        action = request.POST.get("action")

        if action == "solo":
            try:
                method = _save_tournament_registration(
                    tournament, player, request.POST.get("payment_method")
                )
            except RegistrationPaymentError as exc:
                messages.error(request, str(exc))
                return redirect("tournament_register_doubles", slug=slug)
            if method == RegistrationPaymentMethod.ONLINE:
                return _build_tournament_payment_redirect(
                    tournament,
                    next_url=request.build_absolute_uri(
                        reverse("tournament_register_doubles", kwargs={"slug": slug})
                    ),
                    request=request,
                )
            _notify_registration_success(
                request, tournament, [cast(User, request.user)]
            )
            messages.success(
                request,
                "Вы зарегистрированы. Партнёр может присоединиться к вам со своей страницы турнира.",
            )
            return redirect("tournament_detail", slug=slug)

        if action == "join" and solo_teams:
            team_id = _parse_int_post(request, "team_id")
            team = next((t for t in solo_teams if t.id == team_id), None)
            if team:
                return _do_join_team(request, tournament, player, team)
            messages.error(request, "Команда не найдена.")
        elif action == "add_partner":
            partner_id = request.POST.get("partner_id")
            if partner_id:
                return _do_add_partner(request, tournament, player, partner_id)
            messages.error(request, "Укажите партнёра.")

    partner_search_rows = []
    for partner in partner_search_results:
        try:
            options = get_registration_payment_options(tournament, partner.user)
            available_options = [
                option
                for option in options
                if option.value != RegistrationPaymentMethod.ONLINE
            ]
            error = (
                ""
                if available_options
                else "Партнёру нужно сначала оплатить взнос со своей страницы турнира."
            )
        except RegistrationPaymentError as exc:
            available_options = []
            error = str(exc)
        partner_search_rows.append((partner, available_options, error))
    context = {
        "tournament": tournament,
        "solo_teams": solo_teams,
        "partner_search_results": partner_search_results,
        "partner_search_rows": partner_search_rows,
        "payment_options": payment_options,
        "selected_payment_method": request.POST.get("payment_method", ""),
        "persist_messages": True,
    }
    context.update(_get_club_panel_context_for_tournament(request, tournament))
    return render(request, "tournaments/register_doubles.html", context)


def _do_join_team(
    request: HttpRequest, tournament: Tournament, player: Player, team: TournamentTeam
) -> HttpResponse:
    """Атомарно присоединить игрока к свободной команде, проверив оплату и закрытие набора."""
    try:
        method = _save_tournament_registration(
            tournament, player, request.POST.get("payment_method"), team=team
        )
    except RegistrationPaymentError as exc:
        padel_redirect = _redirect_if_padel_entry_missing(request, str(exc))
        if padel_redirect is not None:
            return padel_redirect
        messages.error(request, str(exc))
        return redirect("tournament_register_doubles", slug=tournament.slug)
    if method == RegistrationPaymentMethod.ONLINE:
        return _build_tournament_payment_redirect(
            tournament,
            next_url=request.build_absolute_uri(
                reverse("tournament_register_doubles", kwargs={"slug": tournament.slug})
            ),
            request=request,
        )
    create_notification(
        user=team.player1.user,
        message=f"{player} присоединился к вашей команде в турнире {tournament.name}.",
        url=reverse("tournament_detail", args=[tournament.slug]),
        event_key="tournament.team_joined",
    )
    _notify_registration_success(request, tournament, [cast(User, request.user)])
    messages.success(
        request, f"Вы присоединились к команде с {team.player1}. Регистрация завершена."
    )
    return redirect("tournament_detail", slug=tournament.slug)


def _do_add_partner(
    request: HttpRequest, tournament: Tournament, player: Player, partner_id: str
) -> HttpResponse:
    """Создать команду с указанным партнёром."""
    try:
        partner = Player.objects.get(pk=partner_id)
    except (Player.DoesNotExist, ValueError, TypeError):
        messages.error(request, "Игрок не найден.")
        return redirect("tournament_register_doubles", slug=tournament.slug)

    if tournament.club_id:
        is_active_club_member = ClubMember.objects.filter(
            club=tournament.club,
            user=partner.user,
            status=ClubMemberStatus.ACTIVE,
        ).exists()
        if not is_active_club_member:
            messages.error(
                request,
                "Для клубного турнира можно выбрать партнёра только из активных участников клуба.",
            )
            return redirect("tournament_register_doubles", slug=tournament.slug)

    if partner.id == player.id:
        messages.error(request, "Нельзя добавить себя в пару.")
        return redirect("tournament_register_doubles", slug=tournament.slug)

    try:
        method = _save_tournament_registration(
            tournament,
            player,
            request.POST.get("payment_method"),
            partner=partner,
            partner_payment_method=request.POST.get("partner_payment_method"),
        )
    except RegistrationPaymentError as exc:
        messages.error(request, str(exc))
        return redirect("tournament_register_doubles", slug=tournament.slug)
    if method == RegistrationPaymentMethod.ONLINE:
        return _build_tournament_payment_redirect(
            tournament,
            next_url=request.build_absolute_uri(
                reverse("tournament_register_doubles", kwargs={"slug": tournament.slug})
            ),
            request=request,
        )
    create_notification(
        user=partner.user,
        message=f"{player} добавил вас в команду на турнир {tournament.name}.",
        url=reverse("tournament_detail", args=[tournament.slug]),
        event_key="tournament.partner_added",
    )
    _notify_registration_success(
        request, tournament, [cast(User, request.user), partner.user]
    )
    messages.success(request, f"Команда зарегистрирована: вы и {partner}.")
    return redirect("tournament_detail", slug=tournament.slug)


@login_required
@require_filled_profile
def tournament_join_team(request: HttpRequest, slug: str, team_id: int) -> HttpResponse:
    """Присоединиться к команде (партнёр без пары)."""
    if request.method != "POST":
        return redirect("tournament_detail", slug=slug)
    tournament = get_object_or_404(Tournament, slug=slug)
    if not tournament.is_doubles():
        return HttpResponseBadRequest(
            "Присоединение к команде доступно только в парном турнире."
        )
    team = get_object_or_404(
        TournamentTeam, tournament=tournament, pk=team_id, player2__isnull=True
    )
    player = getattr(request.user, "player", None)
    if player is None:
        player = Player.objects.create(user=request.user)
    return _do_join_team(request, tournament, player, team)


def _export_attachment(
    content: bytes, filename: str, content_type: str
) -> HttpResponse:
    """Ответ со скачиваемым файлом и UTF-8 именем."""
    response = HttpResponse(content, content_type=content_type)
    response["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
    return response


def _document_logos(request, tournament: Tournament):
    """Логотипы шапки: клубы турнира либо знак платформы."""
    from apps.tournaments.exports.logos import logos_for_tournament

    return logos_for_tournament(tournament, request)


@login_required
def tournament_export_regulation(request, slug):
    """Скачать положение о турнире в PDF или Word.

    Формат задаётся query-параметром ``fmt``: ``pdf`` (по умолчанию) или ``docx``.
    Доступен тем же ролям, что и страница управления.
    """
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return HttpResponseForbidden("Нет доступа к управлению этим турниром.")
    fmt = (request.GET.get("fmt") or "pdf").lower()
    from apps.tournaments.exports.regulation import build_regulation_context

    public_url = request.build_absolute_uri(
        reverse("tournament_detail", kwargs={"slug": tournament.slug})
    )
    from apps.core.context_processors import site_branding

    platform_name = str(site_branding(request)["site_brand_copyright"])
    regulation = build_regulation_context(
        tournament,
        public_url=public_url,
        platform_name=platform_name,
    )
    from apps.tournaments.exports.public_qr import public_page_qr

    page_qr = public_page_qr(public_url)
    if fmt == "docx":
        from apps.tournaments.exports.docx_regulation import build_regulation_docx

        payload = build_regulation_docx(
            regulation, _document_logos(request, tournament), page_qr
        )
        content_type = (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )
        filename = f"reglament-{tournament.slug}.docx"
    elif fmt == "pdf":
        from apps.tournaments.exports.pdf import render_pdf

        payload = render_pdf(
            "tournaments/exports/regulation_pdf.html",
            {
                "regulation": regulation,
                "logos": _document_logos(request, tournament),
                "public_qr": page_qr,
            },
        )
        content_type = "application/pdf"
        filename = f"reglament-{tournament.slug}.pdf"
    else:
        return HttpResponseBadRequest("Формат: pdf или docx.")
    log.info("Экспорт регламента {} ({})", tournament.slug, fmt)
    return _export_attachment(payload, filename, content_type)


@login_required
def tournament_export_bracket(request, slug):
    """Скачать сетку турнира в PDF, в том числе пустой бланк выбранного формата."""
    tournament = _tournament_manage_get_any_tournament(request, slug)
    if tournament is None:
        return HttpResponseForbidden("Нет доступа к управлению этим турниром.")
    template = (request.GET.get("template") or "").strip().lower()
    if template and template not in TournamentFormat.values:
        return HttpResponseBadRequest("Неизвестный формат сетки.")
    from apps.core.context_processors import site_branding
    from apps.tournaments.exports.bracket import build_bracket_layout
    from apps.tournaments.exports.pdf import render_pdf

    layout = build_bracket_layout(
        tournament,
        template_format=template or None,
    )
    payload = render_pdf(
        "tournaments/exports/bracket_pdf.html",
        {
            "layout": layout,
            "logos": _document_logos(request, tournament),
            "platform_name": site_branding(request)["site_brand_copyright"],
        },
    )
    filename = (
        f"setka-{tournament.slug}-{template}.pdf"
        if template
        else f"setka-{tournament.slug}.pdf"
    )
    log.info("Экспорт сетки {} (template={})", tournament.slug, template or "default")
    return _export_attachment(payload, filename, "application/pdf")
