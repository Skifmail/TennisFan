"""
Courts views.
"""

from django.conf import settings
from django.contrib import messages
from django.contrib.contenttypes.models import ContentType
from django.core.paginator import Paginator
from django.db.models import Avg, Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string

from apps.comments.models import Comment
from apps.core.text_search import filter_field_contains_ci
from apps.subscriptions.utils import user_can_read_comments, user_can_write_comments
from apps.tournaments.models import Match
from apps.users.models import Player

from .forms import CourtApplicationForm
from .models import Court, CourtRating
from .schedule.queries import (
    DURATION_CHOICES,
    TIME_BUCKET_CHOICES,
    build_catalog_schedule_summaries,
    build_court_detail_schedule,
    fresh_slots_queryset,
    get_schedule_date_options,
    parse_min_duration_param,
    parse_schedule_date_param,
    parse_time_bucket_param,
)
from .surfaces import CourtSurface, filter_courts_by_surfaces, format_surface_labels

# Карточек на странице каталога кортов: хватает на экран и не раздувает вес.
COURTS_PAGE_SIZE = 24


def format_courts_count(count: int) -> str:
    """Склонить «корт» для шапки каталога.

    Args:
        count: Число найденных кортов.

    Returns:
        str: Строка вида «21 корт», «3 корта» или «12 кортов».
    """
    n = abs(count) % 100
    n1 = n % 10
    if 11 <= n <= 19:
        word = "кортов"
    elif n1 == 1:
        word = "корт"
    elif 2 <= n1 <= 4:
        word = "корта"
    else:
        word = "кортов"
    return f"{count} {word}"


def court_list(request):
    """List of courts with average rating."""
    from apps.core.sports import Sport, parse_sport_filter
    from apps.courts.surfaces import (
        PadelSurface,
        filter_courts_by_padel_surfaces,
        filter_courts_by_venue,
        format_padel_surface_labels,
    )

    city = (request.GET.get("city") or "").strip()
    sport_filter = parse_sport_filter(request.GET.get("sport"))
    query = (request.GET.get("q") or "").strip()
    selected_surfaces = request.GET.getlist("surface")

    raw_online = (request.GET.get("online") or "").strip().lower()
    online_only = raw_online in {"1", "true", "on", "yes"}
    selected_schedule_date_str, selected_schedule_date = parse_schedule_date_param(
        request.GET.get("date")
    )
    selected_time_bucket = parse_time_bucket_param(request.GET.get("time"))
    selected_duration = parse_min_duration_param(request.GET.get("duration"))
    schedule_filter_active = (
        online_only
        or (selected_schedule_date is not None)
        or (selected_time_bucket != "any")
        or (selected_duration > 60)
    )

    courts = Court.objects.filter(is_active=True).annotate(
        average_rating=Avg("ratings__score"),
        rating_count=Count("ratings"),
    )

    if query:
        courts = filter_field_contains_ci(
            courts, "name", query, annotation="_court_list_name_l"
        )
    if city:
        courts = filter_field_contains_ci(
            courts, "city", city, annotation="_court_list_city_l"
        )
    courts = filter_courts_by_venue(courts, sport_filter)
    if sport_filter == Sport.PADEL:
        courts = filter_courts_by_padel_surfaces(courts, selected_surfaces)
    else:
        courts = filter_courts_by_surfaces(courts, selected_surfaces)

    is_partial = request.GET.get("partial") == "1"

    matching_slots_qs = fresh_slots_queryset(
        target_date=selected_schedule_date,
        time_bucket=selected_time_bucket,
        min_duration=selected_duration,
    )

    if schedule_filter_active:
        courts_list = list(courts)
        base_court_ids = [c.pk for c in courts_list]
        earliest_slot_by_court: dict[int, tuple] = {}
        if base_court_ids:
            for cid, s_date, s_min in matching_slots_qs.filter(
                court_id__in=base_court_ids
            ).values_list("court_id", "date", "start_minute"):
                candidate = (s_date, int(s_min))
                prev = earliest_slot_by_court.get(cid)
                if prev is None or candidate < prev:
                    earliest_slot_by_court[cid] = candidate

        online_courts_count = len(earliest_slot_by_court)
        has_any_online_schedule = (
            bool(earliest_slot_by_court) or fresh_slots_queryset().exists()
        )
        filtered_courts = [c for c in courts_list if c.pk in earliest_slot_by_court]
        filtered_courts.sort(
            key=lambda c: (
                earliest_slot_by_court[c.pk][0],
                earliest_slot_by_court[c.pk][1],
                c.name.lower(),
            )
        )
        # Одна страница — это до 129 фото кортов. Даже с уменьшенными копиями
        # выводим их порциями, чтобы не качать мегабайты на первом экране.
        page = Paginator(filtered_courts, COURTS_PAGE_SIZE).get_page(
            request.GET.get("page")
        )
        total_courts_count = len(filtered_courts)
    else:
        if is_partial:
            online_courts_count = 0
            has_any_online_schedule = False
        else:
            online_courts_count = (
                matching_slots_qs.filter(court_id__in=courts.values("pk"))
                .values("court_id")
                .distinct()
                .count()
            )
            has_any_online_schedule = (
                bool(online_courts_count) or fresh_slots_queryset().exists()
            )
        page = Paginator(courts.order_by("name", "pk"), COURTS_PAGE_SIZE).get_page(
            request.GET.get("page")
        )
        total_courts_count = page.paginator.count

    for c in page.object_list:
        avg_rating = c.average_rating
        if avg_rating is not None:
            c.average_rating = round(float(avg_rating), 1)
        else:
            c.average_rating = None

    page_court_ids = [c.pk for c in page.object_list]
    schedule_summaries = build_catalog_schedule_summaries(
        page_court_ids,
        target_date=selected_schedule_date,
        time_bucket=selected_time_bucket,
        min_duration=selected_duration,
        preview_limit=6,
    )
    for c in page.object_list:
        c.schedule_summary = schedule_summaries.get(c.pk)

    pagination_params = request.GET.copy()
    pagination_params.pop("page", None)
    pagination_params.pop("partial", None)
    pagination_query = pagination_params.urlencode()

    if is_partial:
        partial_context = {
            "courts": page.object_list,
            "courts_page": page,
            "pagination_query": pagination_query,
            "courts_count": total_courts_count,
            "courts_count_label": format_courts_count(total_courts_count),
            "has_court_filters": bool(
                query or city or selected_surfaces or schedule_filter_active
            ),
            "schedule_filter_active": schedule_filter_active,
            "current_schedule_date": selected_schedule_date_str,
        }
        return HttpResponse(
            render_to_string("courts/_results.html", partial_context),
            content_type="text/html; charset=utf-8",
        )

    base_params = request.GET.copy()
    for param_name in ("online", "date", "time", "duration", "page", "partial"):
        base_params.pop(param_name, None)
    schedule_all_query = base_params.urlencode()

    online_params = base_params.copy()
    online_params["online"] = "1"
    schedule_online_query = online_params.urlencode()

    context = {
        "courts": page.object_list,
        "courts_page": page,
        "pagination_query": pagination_query,
        "courts_count": total_courts_count,
        "courts_count_label": format_courts_count(total_courts_count),
        "has_court_filters": bool(
            query or city or selected_surfaces or schedule_filter_active
        ),
        "current_city": city,
        "current_query": query,
        "current_surfaces": selected_surfaces,
        "current_sport": sport_filter,
        "sport_choices": Sport.choices,
        "surface_choices": (
            PadelSurface.choices
            if sport_filter == Sport.PADEL
            else CourtSurface.choices
        ),
        "catalog_title": (
            "Корты для падела" if sport_filter == Sport.PADEL else "Теннисные корты"
        ),
        "current_surfaces_label": (
            format_padel_surface_labels(selected_surfaces)
            if sport_filter == Sport.PADEL
            else format_surface_labels(selected_surfaces)
        )
        or "Все покрытия",
        "show_schedule_bar": bool(has_any_online_schedule or schedule_filter_active),
        "schedule_filter_active": schedule_filter_active,
        "online_courts_count": online_courts_count,
        "schedule_date_options": get_schedule_date_options(),
        "schedule_time_choices": TIME_BUCKET_CHOICES,
        "schedule_duration_choices": DURATION_CHOICES,
        "current_schedule_date": selected_schedule_date_str,
        "current_schedule_time": selected_time_bucket,
        "current_schedule_duration": selected_duration,
        "schedule_all_query": schedule_all_query,
        "schedule_online_query": schedule_online_query,
    }
    return render(request, "courts/list.html", context)


def matches_for_court(court: Court, *, limit: int = 10):
    """Вернуть сыгранные матчи площадки.

    На проде корт чаще стоит у турнира, а не у самого матча, поэтому
    берём оба варианта: ``Match.court`` и ``Tournament.court``.

    Args:
        court: Площадка, для которой собираем ленту.
        limit: Сколько последних матчей показать.

    Returns:
        QuerySet[Match]: Завершённые и технические матчи, новые сверху.
    """
    return (
        Match.objects.filter(
            Q(court=court) | Q(tournament__court=court),
            status__in=(
                Match.MatchStatus.COMPLETED,
                Match.MatchStatus.WALKOVER,
            ),
        )
        .select_related(
            "tournament",
            "player1__user",
            "player2__user",
        )
        .order_by("-completed_datetime", "-scheduled_datetime", "-pk")[:limit]
    )


def court_detail(request, slug):
    """Court detail page with rating, comments, expanded info."""
    court = get_object_or_404(Court, slug=slug, is_active=True)
    can_read_comments = user_can_read_comments(request.user)
    can_write_comments = user_can_write_comments(request.user)

    # Rating: average and count; current user's rating if any
    rating_agg = court.ratings.aggregate(
        average_rating=Avg("score"),
        rating_count=Count("id"),
    )
    avg_rating = rating_agg["average_rating"]
    if avg_rating is not None:
        court.average_rating = round(float(avg_rating), 1)
    else:
        court.average_rating = None
    court.rating_count = rating_agg["rating_count"] or 0
    user_rating = None
    if request.user.is_authenticated:
        user_rating = CourtRating.objects.filter(court=court, user=request.user).first()
        if user_rating:
            court.user_rating = user_rating.score

    # Comments (generic Comment model for Court) + оценка автора по court.ratings
    ct = ContentType.objects.get_for_model(Court)
    comments = (
        list(
            Comment.objects.filter(
                content_type=ct,
                object_id=court.pk,
            )
            .select_related("author__user")
            .order_by("-created_at")
        )
        if can_read_comments
        else []
    )
    ratings_by_user = dict(court.ratings.values_list("user_id", "score"))
    for c in comments:
        c.author_score = ratings_by_user.get(c.author.user_id)
        c.author_rating_percent = (c.author_score or 0) * 20

    # POST: submit comment + rating (оценка ставится только вместе с комментарием)
    if request.method == "POST" and request.POST.get("action") == "comment":
        if not can_write_comments:
            messages.error(
                request,
                "Комментарии доступны только при активной подписке с разрешением на написание комментариев.",
            )
            return redirect("court_detail", slug=court.slug)
        text = (request.POST.get("text") or "").strip()
        score_raw = request.POST.get("score")
        try:
            score = int(score_raw) if score_raw else None
        except (TypeError, ValueError):
            score = None
        if not (1 <= score <= 5):
            messages.error(request, "Выберите оценку от 1 до 5 звёзд.")
        elif not text or len(text) > 2000:
            messages.error(request, "Введите текст комментария (до 2000 символов).")
        else:
            try:
                player = request.user.player
            except Player.DoesNotExist:
                messages.error(
                    request, "Чтобы оставить комментарий, нужен профиль игрока."
                )
            else:
                comment = Comment.objects.create(
                    content_type=ct,
                    object_id=court.pk,
                    author=player,
                    text=text,
                    is_approved=True,
                )
                CourtRating.objects.update_or_create(
                    court=court,
                    user=request.user,
                    defaults={"score": score},
                )
                try:
                    from apps.core.telegram_notify import notify_court_comment

                    notify_court_comment(comment=comment, court=court, score=score)
                except Exception:
                    pass
                messages.success(request, "Комментарий и оценка сохранены.")
                return redirect("court_detail", slug=court.slug)

    recent_matches = matches_for_court(court)
    _, selected_schedule_date = parse_schedule_date_param(request.GET.get("date"))
    schedule = build_court_detail_schedule(court, selected_date=selected_schedule_date)

    context = {
        "court": court,
        "schedule": schedule,
        "recent_matches": recent_matches,
        "comments": comments,
        "can_read_comments": can_read_comments,
        "can_write_comments": can_write_comments,
        "yandex_maps_api_key": getattr(settings, "YANDEX_MAPS_API_KEY", "") or "",
        "court_has_coords": court.latitude is not None and court.longitude is not None,
    }
    return render(request, "courts/detail.html", context)


def court_application_create(request):
    """Подача заявки на добавление корта. Поля как в админке."""
    if request.method == "POST":
        form = CourtApplicationForm(request.POST, request.FILES)
        if form.is_valid():
            app = form.save()
            from apps.core.telegram_notify import notify_court_application

            notify_court_application(app)
            messages.success(
                request,
                "Заявка отправлена. Мы рассмотрим её и свяжемся с вами. "
                "После одобрения корт появится на сайте.",
            )
            return redirect("court_application_success")
    else:
        form = CourtApplicationForm()
    return render(
        request,
        "courts/application_form.html",
        {"form": form},
    )


def court_application_success(request):
    """Страница после успешной отправки заявки."""
    return render(request, "courts/application_success.html")
