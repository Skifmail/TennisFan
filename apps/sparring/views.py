"""
Sparring views.
"""

import json
import logging
from typing import cast
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages  # pyright: ignore[reportMissingImports]
from django.contrib.auth.decorators import (
    login_required,
)
from django.core.paginator import Paginator
from django.db.models import Prefetch, Q, QuerySet

# pyright: ignore[reportMissingImports]
from django.http import (  # pyright: ignore[reportMissingImports]
    Http404,
    HttpRequest,
    HttpResponse,
    JsonResponse,
)
from django.shortcuts import (
    get_object_or_404,
    redirect,
    render,
)

# pyright: ignore[reportMissingImports]
from django.urls import reverse

# pyright: ignore[reportMissingImports]
from django.views.decorators.http import (
    require_http_methods,
    require_POST,
    require_safe,
)

from apps.core.decorators import require_filled_profile, require_verified_player
from apps.core.home_city_counters import (
    NEW_FILTER_PARAM,
    SPARRINGS_SEEN_COOKIE,
    is_new_filter_enabled,
    mark_list_seen,
    new_items_cutoff,
)
from apps.core.sports import parse_sport_filter, sport_code
from apps.core.text_search import filter_field_contains_ci
from apps.juniors.models import JuniorSparringRequest, JuniorSparringResponse
from apps.sparring.feed import FEED_PAGE_SIZE, rank_sparring_feed
from apps.sparring.formats import SPARRING_FORMAT_OPTIONS, parse_sparring_formats
from apps.users.models import Player, User

from .city_notify import schedule_published_sparring_notify
from .court_suggest import suggest_sparring_courts
from .doubles_services import (
    accept_join_request,
    add_partner_to_author_team,
    cancel_join_request,
    cancel_match_request,
    confirm_match,
    confirm_team_sparring_series,
    create_doubles_request,
    create_join_request,
    delete_match_request,
    reject_join_request,
    remove_team_member,
)
from .forms import (
    DoublesAddPartnerForm,
    DoublesMatchRequestForm,
    SparringInviteForm,
    SparringRequestForm,
    sparring_form_error_messages,
)
from .map import build_sparring_players_map, build_sparring_requests_map
from .models import (
    DoublesJoinRequestStatus,
    DoublesMatchKind,
    DoublesMatchRequest,
    DoublesMatchRequestStatus,
    SparringContact,
    SparringInvitation,
    SparringMatchType,
    SparringRequest,
    SparringResponse,
    TeamSide,
)
from .nearby import (
    NEARBY_PLAYERS_PAGE_SIZE,
    NEARBY_RADIUS_CHOICES,
    coordinates_for_locality,
    filter_by_locality_names,
    narrow_places_by_query,
    nearby_players,
    places_within_radius,
)
from .player_directory import sparring_player_directory
from .player_search import search_players_for_sparring_invite
from .services import (
    accept_sparring_invitation,
    cancel_sparring_invitation,
    cancel_sparring_request,
    confirm_sparring_response,
    delete_sparring_request,
    reject_sparring_invitation,
    reject_sparring_response,
    respond_to_sparring,
)
from .utils import user_has_sparring_access

# Импорт для Telegram уведомлений
try:
    from apps.telegram_bot.notifications import (
        notify_sparring_invitation_created,
    )
except ImportError:
    notify_sparring_invitation_created = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


def _sparring_filter_query(
    *,
    sport: str,
    sparring_type: str,
    city: str,
    category: str,
    level: str,
    preferred_gender: str,
    selected_formats: tuple[str, ...] = (),
    new_only: bool = False,
) -> str:
    """Собрать query string фильтров списка без радиуса «рядом».

    Args:
        sport: Вид спорта.
        sparring_type: Формат спарринга.
        city: Подстрока населённого пункта.
        category: Уровень силы для одиночного спарринга.
        level: Уровень силы для парного и командного спарринга.
        preferred_gender: Предпочитаемый пол соперника.
        selected_formats: Выбранные форматы; пустой набор означает все.
        new_only: Включён ли режим «только новые за 7 дней».

    Returns:
        str: Параметры запроса без ``nearby``.
    """
    params: list[tuple[str, str]] = [
        ("sport", sport),
    ]
    params.extend(("type", code) for code in (selected_formats or (sparring_type,)))
    if new_only:
        params.append((NEW_FILTER_PARAM, "1"))
    if city:
        params.append(("city", city))
    if sparring_type == "singles" and category:
        params.append(("category", category))
    elif level:
        params.append(("level", level))
    if preferred_gender:
        params.append(("preferred_gender", preferred_gender))
    return urlencode(params)


def _nearby_radius(raw: str | None) -> int | None:
    """Радиус поиска в километрах, если он выбран из допустимых значений."""
    try:
        radius = int(raw or "")
    except (TypeError, ValueError):
        return None
    if radius not in NEARBY_RADIUS_CHOICES:
        return None
    return radius


def _filter_by_desired_level(
    queryset: QuerySet, field_name: str, level: str
) -> QuerySet:
    """Оставить заявки, где среди желаемых уровней есть выбранный.

    Уровни хранятся строкой через запятую, поэтому сравниваем не только
    полное значение, но и границы списка.

    Args:
        queryset: Набор заявок одного формата.
        field_name: Имя поля с уровнями (``desired_category`` или ``desired_level``).
        level: Код уровня из фильтра ленты.

    Returns:
        QuerySet: Отфильтрованные заявки.
    """
    return queryset.filter(
        Q(**{field_name: level})
        | Q(**{f"{field_name}__startswith": f"{level},"})
        | Q(**{f"{field_name}__endswith": f",{level}"})
        | Q(**{f"{field_name}__contains": f",{level},"})
    )


def _padel_entry_redirect(
    request: HttpRequest,
    player: Player,
    sport: str | None,
    *,
    as_json: bool = False,
    next_url: str = "",
) -> HttpResponse | None:
    """Редирект на стартовый уровень падела, если он ещё не задан.

    Args:
        request: Текущий HTTP-запрос.
        player: Игрок, который хочет участвовать.
        sport: Код вида спорта заявки.
        as_json: Вернуть JSON вместо редиректа (для POST-откликов).
        next_url: Адрес возврата после сохранения уровня.

    Returns:
        HttpResponse | None: Ответ-блокер или None, если можно продолжать.
    """
    from apps.core.sports import Sport, sport_code
    from apps.users.sport_rating import (
        PADEL_ENTRY_REQUIRED_MSG,
        padel_entry_complete,
        redirect_to_padel_strength,
    )

    if sport_code(sport or Sport.TENNIS) != Sport.PADEL:
        from apps.users.onboarding import STRENGTH_REQUIRED, tennis_strength_set

        if tennis_strength_set(player):
            return None
        if as_json:
            return JsonResponse(
                {
                    "success": False,
                    "error": STRENGTH_REQUIRED,
                    "redirect": reverse("profile_edit"),
                },
                status=403,
            )
        messages.warning(request, STRENGTH_REQUIRED)
        return redirect("profile_edit")
    if padel_entry_complete(player):
        return None
    if as_json:
        from apps.core.redirects import append_next

        return_to = next_url or reverse("sparring_list")
        return JsonResponse(
            {
                "success": False,
                "error": PADEL_ENTRY_REQUIRED_MSG,
                "redirect": append_next(reverse("padel_strength"), return_to),
            },
            status=403,
        )
    return redirect_to_padel_strength(request, next_url=next_url or None)


def sparring_list(request: HttpRequest) -> HttpResponse:
    """Показывает все форматы спаррингов с приоритетом города зрителя.

    Args:
        request: Запрос с необязательными фильтрами и номером страницы.

    Returns:
        Общая лента по десять заявок, либо выбранный формат спарринга.
    """
    from apps.core.sports import Sport, parse_sport_filter

    new_only = is_new_filter_enabled(request.GET.get(NEW_FILTER_PARAM))
    sport_filter = parse_sport_filter(
        request.GET.get("sport"),
        default="all" if new_only else "tennis",
    )
    new_cutoff = new_items_cutoff()
    selected_formats = parse_sparring_formats(request.GET.getlist("type"))
    sparring_type = selected_formats[0] if len(selected_formats) == 1 else "all"

    city = (request.GET.get("city") or "").strip()
    category = request.GET.get("category", "")
    level = request.GET.get("level", "")
    selected_level = category or level
    category = selected_level
    level = selected_level
    preferred_gender = request.GET.get("preferred_gender", "")
    has_access = user_has_sparring_access(request.user)
    nearby_radius = _nearby_radius(request.GET.get("nearby"))
    nearby_list = request.GET.get("nearby_list", "requests")
    if nearby_radius is None or nearby_list not in ("requests", "players"):
        nearby_list = "requests"
    nearby_places = []
    nearby_resolved = False
    nearby_error = ""
    viewer = None
    if request.user.is_authenticated:
        viewer = getattr(request.user, "player", None)
    if nearby_radius is not None:
        if viewer is None or not getattr(viewer, "city", ""):
            nearby_error = (
                "Чтобы искать рядом, войдите и укажите населённый пункт в профиле."
            )
        else:
            origin = coordinates_for_locality(viewer.city)
            if origin is None:
                nearby_error = (
                    f"Для населённого пункта «{viewer.city}» нет координат. "
                    "Пока можно фильтровать по названию."
                )
            else:
                nearby_resolved = True
                nearby_places = places_within_radius(*origin, nearby_radius)
                if city:
                    nearby_places = narrow_places_by_query(nearby_places, city)

    context = {
        "sparring_type": sparring_type,
        "current_city": city,
        "current_category": category,
        "current_level": level,
        "selected_level": selected_level,
        "current_preferred_gender": preferred_gender,
        "has_sparring_access": has_access,
        "current_sport": sport_filter,
        "sport_choices": Sport.choices,
        "nearby_radius_choices": NEARBY_RADIUS_CHOICES,
        "current_nearby": nearby_radius or "",
        "nearby_list": nearby_list,
        "nearby_error": nearby_error,
        "nearby_players_page": None,
        "sparring_filter_query": _sparring_filter_query(
            sport=sport_filter,
            sparring_type=sparring_type,
            city=city,
            category=category,
            level=level,
            preferred_gender=preferred_gender,
            selected_formats=selected_formats,
            new_only=new_only,
        ),
        "is_new_only": new_only,
        "all_sparrings_url": reverse("sparring_list"),
        "yandex_maps_api_key": getattr(settings, "YANDEX_MAPS_API_KEY", "") or "",
        "sparring_map_mode": "requests",
        "sparring_map_url": reverse("sparring_map")
        + "?"
        + urlencode(
            [("sport", sport_filter), *[("type", code) for code in selected_formats]]
        ),
        "tournament_map_url": reverse("tournament_map"),
        "sparring_invite_map_url": reverse("sparring_invite_map"),
    }
    viewer_coords = None
    if viewer is not None:
        viewer_city_value = getattr(viewer, "city", "")
        if viewer_city_value:
            viewer_coords = coordinates_for_locality(viewer_city_value)
    context["sparring_map_viewer_city"] = viewer.city if viewer is not None else ""
    context["sparring_map_viewer_lat"] = viewer_coords[0] if viewer_coords else None
    context["sparring_map_viewer_lng"] = viewer_coords[1] if viewer_coords else None
    query = request.GET.copy()
    query.pop("page", None)
    query.setlist("type", list(selected_formats) or ["all"])
    sport_navigation = []
    for code, label in Sport.choices:
        query["sport"] = code
        sport_navigation.append(
            {"value": code, "label": label, "url": "?" + query.urlencode()}
        )
    context.update(
        {
            "selected_formats": selected_formats,
            "sport_navigation": sport_navigation,
            "format_options": [
                {
                    "value": code,
                    "label": label,
                    "selected": not selected_formats or code in selected_formats,
                }
                for code, label in SPARRING_FORMAT_OPTIONS
            ],
            "format_summary": (
                f"Форматы · {len(selected_formats)}"
                if selected_formats
                else "Все форматы"
            ),
            "active_filter_count": sum(
                bool(value)
                for value in (city, selected_level, preferred_gender, nearby_radius)
            ),
        }
    )

    singles = (
        SparringRequest.objects.filter(
            status=SparringRequest.Status.ACTIVE, match_type="singles"
        )
        .select_related("player__user__subscription__tier")
        .prefetch_related("responses")
    )
    doubles = (
        DoublesMatchRequest.objects.filter(
            status__in=(
                DoublesMatchRequestStatus.OPEN,
                DoublesMatchRequestStatus.FORMING,
                DoublesMatchRequestStatus.READY,
            )
        )
        .select_related("created_by__user__subscription__tier")
        .prefetch_related("teams__members__player__user")
    )
    juniors = (
        JuniorSparringRequest.objects.filter(status=JuniorSparringRequest.Status.ACTIVE)
        .select_related("child", "guardian__user")
        .prefetch_related(
            Prefetch(
                "responses",
                queryset=JuniorSparringResponse.objects.select_related(
                    "player__user", "guardian__user"
                ),
            )
        )
    )
    if selected_formats and "singles" not in selected_formats:
        singles = singles.none()
        juniors = juniors.none()
    if selected_formats:
        kinds = [
            "classic" if code == "doubles" else "team"
            for code in selected_formats
            if code != "singles"
        ]
        doubles = doubles.filter(kind__in=kinds)
    if nearby_resolved:
        names = [place.name for place in nearby_places]
        singles = filter_by_locality_names(singles, names)
        doubles = filter_by_locality_names(doubles, names)
        juniors = filter_by_locality_names(juniors, names)
    elif city:
        singles = filter_field_contains_ci(
            singles, "city", city, annotation="_spr_req_city_l"
        )
        doubles = filter_field_contains_ci(
            doubles, "city", city, annotation="_spr_dbl_city_l"
        )
        juniors = filter_field_contains_ci(
            juniors, "city", city, annotation="_spr_jr_city_l"
        )
    if selected_level:
        singles = _filter_by_desired_level(singles, "desired_category", selected_level)
        doubles = _filter_by_desired_level(doubles, "desired_level", selected_level)
        # У детских заявок нет взрослого уровня силы: они не подходят под фильтр.
        juniors = juniors.none()
    if preferred_gender:
        singles = singles.filter(preferred_gender=preferred_gender)
        doubles = doubles.filter(preferred_gender=preferred_gender)
        juniors = juniors.filter(gender_preference=preferred_gender)
    if new_only:
        singles = singles.filter(created_at__gte=new_cutoff)
        doubles = doubles.filter(created_at__gte=new_cutoff)
        juniors = juniors.filter(created_at__gte=new_cutoff)
    if sport_filter != "all":
        singles = singles.filter(sport=sport_filter)
        doubles = doubles.filter(sport=sport_filter)
        if sport_filter != Sport.TENNIS:
            juniors = juniors.none()
    feed = rank_sparring_feed(
        singles=singles,
        doubles=doubles,
        juniors=juniors,
        viewer_city=viewer.city if viewer is not None else "",
        viewer_id=viewer.pk if viewer is not None else None,
        viewer_user_id=request.user.pk if request.user.is_authenticated else None,
        new_cutoff=new_cutoff,
    )
    context["feed_page"] = Paginator(feed, FEED_PAGE_SIZE).get_page(
        request.GET.get("page")
    )
    context["viewer_city"] = viewer.city if viewer is not None else ""
    pagination_params = request.GET.copy()
    pagination_params.pop("page", None)
    context["feed_pagination_query"] = pagination_params.urlencode()

    if nearby_list == "players" and nearby_places and viewer is not None:
        origin = coordinates_for_locality(viewer.city)
        if origin is not None:
            context["nearby_players_page"] = Paginator(
                nearby_players(
                    places=nearby_places,
                    exclude_player_id=viewer.pk,
                ),
                NEARBY_PLAYERS_PAGE_SIZE,
            ).get_page(request.GET.get("players_page"))

    response = render(request, "sparring/list.html", context)
    mark_list_seen(response, SPARRINGS_SEEN_COOKIE, secure=request.is_secure())
    return response


@require_safe
def sparring_map(request: HttpRequest) -> JsonResponse:
    """Активные спарринги по городам для интерактивной карты."""
    sport = parse_sport_filter(request.GET.get("sport"))
    formats = parse_sparring_formats(request.GET.getlist("type"))
    return JsonResponse(
        build_sparring_requests_map(sport=sport, formats=formats),
        safe=False,
    )


@login_required
def sparring_invite_map(request: HttpRequest) -> JsonResponse:
    """Игроки платформы по городам для карты приглашений."""
    if not user_has_sparring_access(request.user):
        return JsonResponse(
            {"error": "Доступ к спаррингам предоставляется по подписке."},
            status=403,
        )
    try:
        player = request.user.player
    except (AttributeError, Player.DoesNotExist):
        return JsonResponse({"error": "Заполните профиль игрока."}, status=400)
    return JsonResponse(build_sparring_players_map(player), safe=False)


@login_required
def sparring_court_suggest(request):
    """Корты каталога для поля «Предпочтительное место»."""
    return JsonResponse(
        {
            "courts": suggest_sparring_courts(
                query=request.GET.get("q", ""),
                city=request.GET.get("city", ""),
                sport=request.GET.get("sport", ""),
            )
        }
    )


@login_required
@require_filled_profile
@require_verified_player
def sparring_create(request):
    """Создать заявку на спарринг: одиночный (1×1) или парный (2×2)."""
    if not user_has_sparring_access(request.user):
        messages.error(
            request,
            "Доступ к спаррингам предоставляется по подписке. Оформите подписку Silver, Gold или Diamond.",
        )
        return redirect("pricing")

    try:
        player = request.user.player
    except (AttributeError, Player.DoesNotExist):
        messages.error(request, "Заполните профиль игрока.")
        return redirect("profile_edit")

    intended_sport = (
        request.POST.get("sport")
        if request.method == "POST"
        else request.GET.get("sport")
    )
    blocked = _padel_entry_redirect(request, player, intended_sport)
    if blocked is not None:
        return blocked

    sparring_type = request.GET.get("type", "singles")
    if request.method == "POST":
        sparring_type = request.POST.get("sparring_type", "singles")

    if sparring_type not in ("singles", "doubles", "team"):
        sparring_type = "singles"

    sport_value = sport_code(intended_sport)
    form_initial = {"city": getattr(player, "city", "") or "", "sport": sport_value}

    if sparring_type in ("doubles", "team"):
        if request.method == "POST":
            form = DoublesMatchRequestForm(request.POST)
            if form.is_valid():
                try:
                    kind = (
                        DoublesMatchKind.TEAM
                        if sparring_type == "team"
                        else DoublesMatchKind.CLASSIC
                    )
                    req = create_doubles_request(
                        created_by=player,
                        city=form.cleaned_data.get("city", ""),
                        preferred_gender=form.cleaned_data.get("preferred_gender", ""),
                        is_friendly=form.cleaned_data.get("is_friendly", False),
                        description=form.cleaned_data.get("description", ""),
                        preferred_days=form.cleaned_data.get("preferred_days", ""),
                        preferred_time=form.cleaned_data.get("preferred_time", ""),
                        desired_level=form.cleaned_data.get("desired_level", ""),
                        desired_age_min=form.cleaned_data.get("desired_age_min"),
                        desired_age_max=form.cleaned_data.get("desired_age_max"),
                        preferred_location=form.cleaned_data.get(
                            "preferred_location", ""
                        ),
                        kind=kind,
                        sport=form.cleaned_data.get("sport") or "tennis",
                    )
                    schedule_published_sparring_notify(
                        kind="team" if sparring_type == "team" else "doubles",
                        pk=req.pk,
                    )
                    messages.success(
                        request,
                        (
                            "Заявка на командный спарринг создана."
                            if sparring_type == "team"
                            else "Заявка на парный матч создана."
                        ),
                    )
                    return redirect("doubles_detail", pk=req.pk)
                except Exception as e:
                    messages.error(request, str(e))
        else:
            form = DoublesMatchRequestForm(initial=form_initial)
    else:
        if request.method == "POST":
            form = SparringRequestForm(request.POST)
            if form.is_valid():
                sparring = form.save(commit=False)
                sparring.player = player
                sparring.match_type = SparringMatchType.SINGLES
                sparring.save()
                schedule_published_sparring_notify(kind="singles", pk=sparring.pk)
                messages.success(
                    request,
                    "Заявка создана. Она в списке «Мои заявки».",
                )
                return redirect(f"{reverse('sparring_my_requests')}?type=singles")
        else:
            form = SparringRequestForm(initial=form_initial)

    return render(
        request,
        "sparring/create.html",
        {
            "form": form,
            "sparring_type": sparring_type,
            "form_error_messages": sparring_form_error_messages(form),
        },
    )


@require_http_methods(["GET", "POST"])
@login_required
def sparring_edit(request, pk):
    """Edit own sparring request."""
    if not user_has_sparring_access(request.user):
        messages.error(request, "Нет доступа к спаррингам.")
        return redirect("sparring_list")

    sparring = get_object_or_404(SparringRequest, pk=pk)
    if sparring.player.user_id != request.user.id:
        raise Http404

    if request.method == "POST":
        form = SparringRequestForm(request.POST, instance=sparring)
        if form.is_valid():
            blocked = _padel_entry_redirect(
                request,
                sparring.player,
                form.cleaned_data.get("sport"),
            )
            if blocked is not None:
                return blocked
            form.save()
            messages.success(request, "Заявка обновлена.")
            return redirect("sparring_my_requests")
    else:
        form = SparringRequestForm(instance=sparring)

    return render(
        request,
        "sparring/edit.html",
        {
            "form": form,
            "sparring": sparring,
            "form_error_messages": sparring_form_error_messages(form),
        },
    )


@require_POST
@login_required
def sparring_delete(request, pk):
    """Удалить свою заявку, если по ней ещё не создан матч."""
    sparring = get_object_or_404(SparringRequest, pk=pk)
    if sparring.player.user_id != request.user.id:
        raise Http404
    try:
        delete_sparring_request(sparring.pk, request.user.pk)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("sparring_my_requests")
    messages.success(request, "Заявка удалена.")
    return redirect("sparring_my_requests")


@require_POST
@login_required
def sparring_cancel(request, pk):
    """Закрыть свою свежую заявку без изменения созданного матча."""
    sparring = get_object_or_404(SparringRequest, pk=pk)
    if sparring.player.user_id != request.user.id:
        raise Http404
    try:
        cancel_sparring_request(sparring.pk, request.user.pk)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("sparring_my_requests")
    messages.success(request, "Заявка отменена.")
    return redirect("sparring_my_requests")


@login_required
def sparring_my_requests(request):
    """Объединённый список заявок пользователя: одиночный (1×1) и парный (2×2)."""
    try:
        player = request.user.player
    except (AttributeError, Player.DoesNotExist):
        messages.error(request, "Заполните профиль игрока.")
        return redirect("profile_edit")

    sparring_type = request.GET.get("type", "singles")
    if sparring_type not in ("singles", "doubles", "team"):
        sparring_type = "singles"

    has_access = user_has_sparring_access(request.user)
    context = {
        "sparring_type": sparring_type,
        "has_sparring_access": has_access,
    }

    if sparring_type == "singles":
        requests_qs = (
            SparringRequest.objects.filter(player=player)
            .prefetch_related("responses__respondent__user", "responses__match")
            .order_by("-created_at")
        )
        context["sparring_requests"] = requests_qs
    else:
        doubles_qs = (
            DoublesMatchRequest.objects.filter(created_by=player)
            .select_related("created_by__user", "match")
            .prefetch_related(
                "teams__members__player__user", "join_requests__members__player__user"
            )
            .order_by("-created_at")
        )
        if sparring_type == "doubles":
            doubles_qs = doubles_qs.filter(kind=DoublesMatchKind.CLASSIC)
        else:
            doubles_qs = doubles_qs.filter(kind=DoublesMatchKind.TEAM)
        context["doubles_requests"] = doubles_qs

    return render(request, "sparring/my_requests.html", context)


@require_POST
@login_required
def sparring_confirm_response(request, response_id):
    """
    Подтвердить отклик и создать матч из спарринга.
    POST /sparring/response/<id>/confirm/
    """
    if not user_has_sparring_access(request.user):
        messages.error(request, "Нет доступа к спаррингам.")
        return redirect("sparring_list")

    try:
        response = SparringResponse.objects.select_related(
            "sparring_request__player", "respondent"
        ).get(pk=response_id)
    except SparringResponse.DoesNotExist:
        messages.error(request, "Отклик не найден.")
        return redirect("sparring_my_requests")

    # Проверяем, что пользователь - автор заявки
    if response.sparring_request.player.user_id != request.user.id:
        messages.error(request, "Вы не можете подтвердить этот отклик.")
        return redirect("sparring_my_requests")

    # Проверяем, что отклик еще не принят
    if response.status == SparringResponse.ResponseStatus.ACCEPTED:
        messages.warning(request, "Этот отклик уже принят.")
        return redirect("sparring_my_requests")

    # Проверяем, что заявка еще активна
    if response.sparring_request.status != SparringRequest.Status.ACTIVE:
        messages.error(request, "Заявка уже закрыта.")
        return redirect("sparring_my_requests")

    try:
        match = confirm_sparring_response(response.pk, request.user.pk)

        messages.success(
            request,
            f"Матч создан! Вы играете с {response.respondent}. Дедлайн: {match.deadline.strftime('%d.%m.%Y')}.",
        )
        logger.info(
            "Sparring match created: %s from response %s by user %s",
            match.pk,
            response.pk,
            request.user.id,
        )
    except ValueError as e:
        messages.error(request, str(e))
        logger.error("Failed to create sparring match: %s", e)
    except Exception:
        messages.error(request, "Ошибка при создании матча.")
        logger.exception(
            "Failed to create sparring match from response %s", response.pk
        )

    return redirect("sparring_my_requests")


@require_POST
@login_required
def sparring_reject_response(request: HttpRequest, response_id: int) -> HttpResponse:
    """Отклонить отклик на заявку, оставив заявку открытой для других игроков."""
    if not user_has_sparring_access(request.user):
        messages.error(request, "Нет доступа к спаррингам.")
        return redirect("sparring_list")

    try:
        reject_sparring_response(response_id, request.user.pk)
    except ValueError as exc:
        messages.error(request, str(exc))
    except Exception:
        messages.error(request, "Не удалось отклонить отклик. Попробуйте позже.")
        logger.exception("Failed to reject sparring response %s", response_id)
    else:
        messages.success(request, "Отклик отклонён. Заявка осталась открытой.")
        logger.info(
            "Sparring response rejected: response_id=%s by user=%s",
            response_id,
            request.user.id,
        )
    return redirect("sparring_my_requests")


@require_http_methods(["GET", "POST"])
@login_required
# Основной профиль mypy не проверяет типы декораторов, в отличие от строгого.
@require_filled_profile  # type: ignore[untyped-decorator, unused-ignore]
@require_verified_player  # type: ignore[untyped-decorator, unused-ignore]
def sparring_respond(request: HttpRequest, pk: int) -> HttpResponse:
    """
    Записать отклик; контакты автора остаются закрытыми до создания матча.

    GET /sparring/<id>/respond/ — вернуть зрителя в ленту с пояснением.
    POST /sparring/<id>/respond/ — записать отклик, уведомить автора;
    JSON со статусом отклика без контактов.
    """
    logger.debug(
        "sparring_respond: user=%s, pk=%s, method=%s",
        request.user.id,
        pk,
        request.method,
    )

    user = cast(User, request.user)
    if not user_has_sparring_access(user):
        if request.method == "POST":
            return JsonResponse(
                {"success": False, "error": "Доступ к спаррингам по подписке."},
                status=403,
            )
        messages.error(request, "Доступ к спаррингам по подписке.")
        return redirect("pricing")

    try:
        sparring = SparringRequest.objects.select_related("player").get(
            pk=pk,
            status=SparringRequest.Status.ACTIVE,
        )
        logger.debug("sparring_respond: found sparring request %s", sparring.pk)
    except SparringRequest.DoesNotExist:
        logger.warning(
            "sparring_respond: sparring request %s not found or not active", pk
        )
        if request.method == "POST":
            return JsonResponse(
                {"success": False, "error": "Заявка не найдена или уже закрыта."},
                status=404,
            )
        messages.error(request, "Заявка не найдена или уже закрыта.")
        return redirect("sparring_list")
    valid_methods = ("telegram", "whatsapp", "max")

    if request.method == "GET":
        messages.info(
            request,
            "Отправьте отклик кнопкой в карточке заявки. Контакты откроются после создания матча.",
        )
        return redirect("sparring_list")

    # POST: method опционален, по умолчанию telegram (только для записи)
    method = "telegram"
    if request.content_type and "application/json" in request.content_type:
        try:
            data = json.loads(request.body or "{}")
            m = (data.get("method") or "").lower()
            if m in valid_methods:
                method = m
        except (ValueError, TypeError):
            pass

    try:
        respondent = user.player
        logger.debug("sparring_respond: respondent=%s", respondent.pk)
    except (AttributeError, Player.DoesNotExist):
        logger.warning(
            "sparring_respond: user %s has no player profile", request.user.id
        )
        if request.method == "POST":
            return JsonResponse(
                {"success": False, "error": "Заполните профиль игрока."},
                status=400,
            )
        messages.error(request, "Заполните профиль игрока.")
        return redirect("profile_edit")

    blocked = _padel_entry_redirect(
        request,
        respondent,
        sparring.sport,
        as_json=request.method == "POST",
    )
    if blocked is not None:
        return blocked

    if respondent.id == sparring.player_id:
        logger.warning(
            "sparring_respond: user %s tried to respond to own request", request.user.id
        )
        if request.method == "POST":
            return JsonResponse(
                {"success": False, "error": "Нельзя откликнуться на свою заявку."},
                status=400,
            )
        messages.error(request, "Нельзя откликнуться на свою заявку.")
        return redirect("sparring_list")

    try:
        obj, created = respond_to_sparring(
            sparring.pk, respondent, contact_method=method
        )
        sparring = obj.sparring_request
        logger.info(
            "sparring_respond: response %s %s (sparring=%s, respondent=%s)",
            "created" if created else "updated",
            obj.pk,
            sparring.pk,
            respondent.pk,
        )
    except ValueError as exc:
        if request.method == "POST":
            return JsonResponse({"success": False, "error": str(exc)}, status=409)
        messages.error(request, str(exc))
        return redirect("sparring_list")
    except Exception as exc:
        logger.error("Failed to save sparring response: %s", type(exc).__name__)
        if request.method == "POST":
            return JsonResponse(
                {
                    "success": False,
                    "error": "Не удалось сохранить отклик. Попробуйте позже.",
                },
                status=500,
            )
        messages.error(request, "Ошибка при сохранении отклика. Попробуйте позже.")
        return redirect("sparring_list")

    hours = sparring.confirmation_hours_left
    deadline_hint = f" Автор должен ответить в течение {hours} ч." if hours else ""
    return JsonResponse(
        {
            "success": True,
            "status": obj.status,
            "message": ("Отклик успешно отправлен!" if created else "Отклик обновлён.")
            + deadline_hint
            + " Контакты откроются после создания матча.",
        }
    )


# ---------------------------------------------------------------------------
# Парный спарринг 2×2
# ---------------------------------------------------------------------------


def doubles_detail(request, pk):
    """Детальная страница заявки на парный матч: команды, отклики, действия.

    Доступна всем пользователям. Неавторизованные видят только информацию без действий.
    """
    req = get_object_or_404(
        DoublesMatchRequest.objects.select_related(
            "created_by__user", "match"
        ).prefetch_related(
            "teams__members__player__user",
            "join_requests__members__player__user",
        ),
        pk=pk,
    )
    try:
        player = request.user.player
    except (AttributeError, Player.DoesNotExist):
        player = None

    is_author = bool(player and req.created_by_id == player.id)
    is_team_sparring = req.kind == DoublesMatchKind.TEAM
    author_team = req.teams.filter(side=TeamSide.AUTHOR).first()
    opponent_team = req.teams.filter(side=TeamSide.OPPONENT).first()
    pending_join_requests = req.join_requests.filter(
        status=DoublesJoinRequestStatus.PENDING
    )

    can_confirm = (
        is_author
        and not req.confirmed_at
        and not req.match_id
        and req.status == DoublesMatchRequestStatus.READY
        and author_team
        and opponent_team
        and author_team.members.count() == 2
        and opponent_team.members.count() == 2
    )
    can_edit_teams = (
        is_author
        and not req.confirmed_at
        and not req.match_id
        and req.status
        in (
            DoublesMatchRequestStatus.OPEN,
            DoublesMatchRequestStatus.FORMING,
            DoublesMatchRequestStatus.READY,
        )
    )
    exclude_for_partner = set()
    if author_team:
        exclude_for_partner = set(
            author_team.members.values_list("player_id", flat=True)
        )
    if opponent_team:
        exclude_for_partner |= set(
            opponent_team.members.values_list("player_id", flat=True)
        )

    add_partner_form = None
    if can_edit_teams and author_team and author_team.members.count() < 2:
        add_partner_form = DoublesAddPartnerForm(exclude_player_ids=exclude_for_partner)

    member_contacts: list[tuple[Player, list[SparringContact]]] = []
    if player is not None and req.match_id is not None:
        participants = {
            member.player_id
            for team in req.teams.all()
            for member in team.members.all()
        }
        if player.pk in participants:
            member_contacts = req.member_contacts(exclude_player_id=player.pk)

    return render(
        request,
        "sparring/doubles_detail.html",
        {
            "doubles_request": req,
            "author_team": author_team,
            "opponent_team": opponent_team,
            "pending_join_requests": pending_join_requests,
            "is_author": is_author,
            "player": player,
            "can_confirm": can_confirm,
            "can_edit_teams": can_edit_teams,
            "add_partner_form": add_partner_form,
            "is_team_sparring": is_team_sparring,
            "member_contacts": member_contacts,
            "has_sparring_access": user_has_sparring_access(request.user),
        },
    )


@require_POST
@login_required
@require_verified_player
def doubles_join(request, pk):
    """Откликнуться на заявку: в команду автора или соперников, один или с партнёром."""
    try:
        player = request.user.player
    except (AttributeError, Player.DoesNotExist):
        messages.error(request, "Заполните профиль игрока.")
        return redirect("profile_edit")

    match_request = get_object_or_404(DoublesMatchRequest, pk=pk)
    blocked = _padel_entry_redirect(
        request,
        player,
        match_request.sport,
        next_url=reverse("doubles_detail", kwargs={"pk": pk}),
    )
    if blocked is not None:
        return blocked

    target_side = request.POST.get("target_side")
    partner_id = request.POST.get("partner_id")
    if target_side not in (TeamSide.AUTHOR, TeamSide.OPPONENT):
        messages.error(request, "Укажите, в какую команду хотите вступить.")
        return redirect("doubles_detail", pk=pk)

    players = [player]
    if partner_id:
        try:
            partner = Player.objects.get(pk=int(partner_id))
            if partner.id != player.id:
                players.append(partner)
        except (ValueError, Player.DoesNotExist):
            pass

    from apps.core.sports import Sport, sport_code
    from apps.users.sport_rating import padel_entry_complete

    if sport_code(match_request.sport) == Sport.PADEL:
        for candidate in players:
            if candidate.id == player.id:
                continue
            if not padel_entry_complete(candidate):
                messages.error(
                    request,
                    "Партнёр ещё не указал уровень игры в паделе.",
                )
                return redirect("doubles_detail", pk=pk)

    try:
        create_join_request(
            match_request_id=pk,
            created_by=player,
            target_side=target_side,
            players=players,
        )
        messages.success(request, "Отклик отправлен. Ожидайте решения автора заявки.")
    except (PermissionError, ValueError) as e:
        messages.error(request, str(e))
    return redirect("doubles_detail", pk=pk)


@require_POST
@login_required
def doubles_accept_join(request, pk, join_request_id):
    """Принять отклик (только автор). Уведомление в ЛК и Telegram всем из отклика."""
    try:
        player = request.user.player
    except (AttributeError, Player.DoesNotExist):
        return redirect("profile_edit")
    try:
        accept_join_request(
            match_request_id=pk,
            join_request_id=join_request_id,
            accepted_by=player,
        )
        messages.success(request, "Отклик принят.")
    except (PermissionError, ValueError) as e:
        messages.error(request, str(e))
    return redirect("doubles_detail", pk=pk)


@require_POST
@login_required
def doubles_reject_join(request, pk, join_request_id):
    """Отклонить отклик (только автор)."""
    try:
        player = request.user.player
    except (AttributeError, Player.DoesNotExist):
        return redirect("profile_edit")
    try:
        reject_join_request(
            match_request_id=pk,
            join_request_id=join_request_id,
            rejected_by=player,
        )
        messages.info(request, "Отклик отклонён.")
    except (PermissionError, ValueError) as e:
        messages.error(request, str(e))
    return redirect("doubles_detail", pk=pk)


@require_POST
@login_required
def doubles_cancel_join(request, join_request_id):
    """Отменить свой отклик."""
    try:
        player = request.user.player
    except (AttributeError, Player.DoesNotExist):
        return redirect("profile_edit")
    try:
        cancel_join_request(join_request_id=join_request_id, cancelled_by=player)
        messages.success(request, "Отклик отменён.")
    except (PermissionError, ValueError) as e:
        messages.error(request, str(e))
    next_url = (
        request.POST.get("next")
        or request.META.get("HTTP_REFERER")
        or reverse("doubles_list")
    )
    return redirect(next_url)


@require_POST
@login_required
def doubles_add_partner(request, pk):
    """Добавить партнёра в команду автора."""
    try:
        player = request.user.player
    except (AttributeError, Player.DoesNotExist):
        return redirect("profile_edit")
    partner_id = request.POST.get("player_id")
    if not partner_id:
        messages.error(request, "Выберите игрока.")
        return redirect("doubles_detail", pk=pk)
    try:
        add_partner_to_author_team(
            match_request_id=pk,
            player_id=int(partner_id),
            added_by=player,
        )
        messages.success(request, "Партнёр добавлен в команду.")
    except (PermissionError, ValueError) as e:
        messages.error(request, str(e))
    return redirect("doubles_detail", pk=pk)


@require_POST
@login_required
def doubles_remove_member(request, pk):
    """Удалить участника из команды (только автор)."""
    try:
        player = request.user.player
    except (AttributeError, Player.DoesNotExist):
        return redirect("profile_edit")
    team_side = request.POST.get("team_side")
    member_player_id = request.POST.get("player_id")
    if not team_side or not member_player_id:
        messages.error(request, "Не указаны команда или игрок.")
        return redirect("doubles_detail", pk=pk)
    try:
        remove_team_member(
            match_request_id=pk,
            team_side=team_side,
            player_id=int(member_player_id),
            removed_by=player,
        )
        messages.success(request, "Участник удалён из команды.")
    except (PermissionError, ValueError) as e:
        messages.error(request, str(e))
    return redirect("doubles_detail", pk=pk)


@require_POST
@login_required
def doubles_confirm(request, pk):
    """Подтвердить состав и создать матч или серию матчей (для командного спарринга)."""
    try:
        player = request.user.player
    except (AttributeError, Player.DoesNotExist):
        return redirect("profile_edit")
    try:
        req = DoublesMatchRequest.objects.get(pk=pk)
    except DoublesMatchRequest.DoesNotExist:
        messages.error(request, "Заявка не найдена.")
        return redirect("sparring_my_requests")

    try:
        if req.kind == DoublesMatchKind.TEAM:
            matches = confirm_team_sparring_series(
                match_request_id=pk,
                confirmed_by=player,
            )
            messages.success(
                request,
                (
                    "Матчи командного спарринга созданы! "
                    "Проверьте раздел «Мои матчи» для внесения результатов."
                ),
            )
            logger.info(
                "Team sparring matches created from request %s by user %s "
                "(total_matches=%s)",
                pk,
                request.user.id,
                len(matches),
            )
            return redirect("doubles_detail", pk=pk)
        match = confirm_match(match_request_id=pk, confirmed_by=player)
        messages.success(
            request, "Матч создан! Перейдите в «Мои матчи» для внесения результата."
        )
        return redirect("match_detail", pk=match.pk)
    except (PermissionError, ValueError) as e:
        messages.error(request, str(e))
        return redirect("doubles_detail", pk=pk)


@require_POST
@login_required
def doubles_cancel_request(request, pk):
    """Отменить заявку на парный матч."""
    try:
        player = request.user.player
    except (AttributeError, Player.DoesNotExist):
        return redirect("profile_edit")
    try:
        cancel_match_request(match_request_id=pk, cancelled_by=player)
        messages.success(request, "Заявка отменена.")
    except (PermissionError, ValueError) as e:
        messages.error(request, str(e))
    return redirect("doubles_my_requests")


@require_POST
@login_required
def doubles_delete_request(request, pk):
    """Удалить свою заявку на парный или командный спарринг."""
    try:
        player = request.user.player
    except (AttributeError, Player.DoesNotExist):
        return redirect("profile_edit")
    match_request = get_object_or_404(DoublesMatchRequest, pk=pk)
    list_type = "team" if match_request.kind == DoublesMatchKind.TEAM else "doubles"
    try:
        delete_match_request(match_request_id=pk, deleted_by=player)
        messages.success(request, "Заявка удалена.")
    except (PermissionError, ValueError) as exc:
        messages.error(request, str(exc))
    return redirect(f"{reverse('sparring_my_requests')}?type={list_type}")


# ---------------------------------------------------------------------------
# Приглашения на спарринг по поиску игрока
# ---------------------------------------------------------------------------


def player_directory_context(
    player: Player,
    *,
    selected_player: Player | None,
    search_query: str,
) -> dict[str, object]:
    """Подготовить данные справочника игроков и статусов приглашений.

    Args:
        player: Игрок, открывший страницу.
        selected_player: Игрок, выбранный ссылкой ``?invitee=``.
        search_query: Текущий поисковый запрос.

    Returns:
        dict[str, object]: Контекст шаблона для списка игроков по городам.
    """
    pending_ids = set(
        SparringInvitation.objects.filter(
            inviter=player,
            status=SparringInvitation.Status.PENDING,
        ).values_list("invitee_id", flat=True)
    )

    context: dict[str, object] = {
        "viewer_city": (player.city or "").strip(),
        "pending_invitation_ids": pending_ids,
        "directory_shown": len(search_query) < 2,
        "directory_local": None,
        "directory_cities": [],
        "directory_total": 0,
    }
    if len(search_query) >= 2:
        return context

    local, cities = sparring_player_directory(
        player,
        exclude_ids=[selected_player.pk] if selected_player else (),
    )
    groups = ([local] if local else []) + cities

    context.update(
        {
            "directory_local": local,
            "directory_cities": cities,
            "directory_total": sum(group.total for group in groups),
        }
    )
    return context


@login_required
@require_filled_profile
@require_verified_player
def sparring_invite(request):
    """Поиск игрока по ФИО или email и отправка приглашения на спарринг."""
    if not user_has_sparring_access(request.user):
        messages.error(
            request,
            "Доступ к спаррингам предоставляется по подписке. Оформите подписку Silver, Gold или Diamond.",
        )
        return redirect("pricing")

    try:
        player = request.user.player
    except (AttributeError, Player.DoesNotExist):
        messages.error(request, "Заполните профиль игрока.")
        return redirect("profile_edit")

    blocked = _padel_entry_redirect(request, player, "tennis")
    if blocked is not None:
        return blocked

    search_query = (request.GET.get("q") or request.POST.get("return_q") or "").strip()
    search_results: list[Player] = []
    selected_player = None
    invitee_raw = request.GET.get("invitee") or request.POST.get("invitee_id")
    if invitee_raw and not search_query:
        selected_player = (
            Player.objects.select_related("user")
            .filter(pk=invitee_raw, is_bye=False)
            .exclude(pk=player.pk)
            .first()
        )
    if search_query and len(search_query) >= 2:
        search_results = list(
            search_players_for_sparring_invite(
                search_query,
                exclude_player_id=player.pk,
            )
        )

    if request.method == "POST":
        form = SparringInviteForm(request.POST)
        if form.is_valid():
            invitee_id = form.cleaned_data["invitee_id"]
            try:
                invitee = Player.objects.select_related("user").get(pk=invitee_id)
            except Player.DoesNotExist:
                messages.error(request, "Игрок не найден.")
                return redirect("sparring_invite")

            if invitee.pk == player.pk:
                messages.error(request, "Нельзя пригласить самого себя.")
                return redirect("sparring_invite")

            if SparringInvitation.objects.filter(
                inviter=player,
                invitee=invitee,
                status=SparringInvitation.Status.PENDING,
            ).exists():
                messages.error(
                    request,
                    "У вас уже есть активное приглашение этому игроку.",
                )
                return redirect("sparring_my_invitations")

            inv = SparringInvitation.objects.create(
                inviter=player,
                invitee=invitee,
                is_friendly=form.cleaned_data["is_friendly"],
                proposed_date=form.cleaned_data.get("proposed_date"),
            )
            if notify_sparring_invitation_created is not None:
                try:
                    notify_sparring_invitation_created(inv)
                except Exception as e:
                    logger.warning(
                        "notify_sparring_invitation_created failed: %s",
                        e,
                    )
            messages.success(
                request,
                f"Приглашение отправлено игроку {invitee}.",
            )
            return redirect("sparring_my_invitations")
        messages.error(request, form.errors.as_text() or "Проверьте данные формы.")

    viewer_coords = coordinates_for_locality(player.city)
    return render(
        request,
        "sparring/invite.html",
        {
            "search_query": search_query,
            "search_results": search_results,
            "selected_player": selected_player,
            "yandex_maps_api_key": getattr(settings, "YANDEX_MAPS_API_KEY", "") or "",
            "sparring_map_mode": "players",
            "sparring_map_url": reverse("sparring_map"),
            "sparring_invite_map_url": reverse("sparring_invite_map"),
            "tournament_map_url": reverse("tournament_map"),
            "sparring_map_viewer_lat": viewer_coords[0] if viewer_coords else None,
            "sparring_map_viewer_lng": viewer_coords[1] if viewer_coords else None,
            "sparring_map_viewer_city": player.city,
            **player_directory_context(
                player,
                selected_player=selected_player,
                search_query=search_query,
            ),
        },
    )


@login_required
@require_filled_profile
@require_verified_player
def sparring_my_invitations(request):
    """История приглашений на спарринг: исходящие и входящие."""
    try:
        player = request.user.player
    except (AttributeError, Player.DoesNotExist):
        messages.error(request, "Заполните профиль игрока.")
        return redirect("profile_edit")

    sent = (
        SparringInvitation.objects.filter(inviter=player)
        .select_related("invitee__user", "match")
        .order_by("-created_at")
    )
    received = (
        SparringInvitation.objects.filter(invitee=player)
        .select_related("inviter__user", "match")
        .order_by("-created_at")
    )
    return render(
        request,
        "sparring/my_invitations.html",
        {
            "sent_invitations": sent,
            "received_invitations": received,
            "has_sparring_access": user_has_sparring_access(request.user),
        },
    )


@require_POST
@login_required
@require_filled_profile
@require_verified_player
def sparring_invitation_accept(request, pk):
    """Принять приглашение на спарринг (приглашённый игрок)."""
    if not user_has_sparring_access(request.user):
        messages.error(request, "Нужна подписка с доступом к спаррингам.")
        return redirect("pricing")
    try:
        match = accept_sparring_invitation(pk, request.user.id)
    except ValueError as e:
        messages.error(request, str(e))
        return redirect("sparring_my_invitations")

    messages.success(request, "Приглашение принято, матч создан.")
    return redirect("match_detail", pk=match.pk)


@require_POST
@login_required
def sparring_invitation_reject(request, pk):
    """Отклонить приглашение на спарринг."""
    try:
        reject_sparring_invitation(pk, request.user.id)
    except ValueError as e:
        messages.error(request, str(e))
        return redirect("sparring_my_invitations")
    messages.success(request, "Приглашение отклонено.")
    return redirect("sparring_my_invitations")


@require_POST
@login_required
def sparring_invitation_cancel(request, pk):
    """Отменить исходящее приглашение."""
    try:
        cancel_sparring_invitation(pk, request.user.id)
    except ValueError as e:
        messages.error(request, str(e))
        return redirect("sparring_my_invitations")
    messages.success(request, "Приглашение отменено.")
    return redirect("sparring_my_invitations")
