"""
Training views.
"""

import logging
from typing import cast
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Case, IntegerField, Prefetch, Q, Value, When
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import (
    require_http_methods,
    require_POST,
    require_safe,
)
from loguru import logger as loguru_logger

from apps.content.utils import generate_unique_slug
from apps.core.contact_utils import normalize_russian_phone
from apps.core.decorators import login_required_with_message
from apps.core.geo import GeoRegion
from apps.core.metrika import (
    COACH_APPLICATION_SUCCESS,
    TRAINING_ENROLL_SUCCESS,
    queue_metrika_goal,
)
from apps.core.text_search import filter_field_contains_ci

from .billing_services import CoachAccessStatus, get_coach_access_status
from .catalog_presentation import (
    prioritize_catalog_coaches,
    prioritize_catalog_trainings,
)
from .coach_services import (
    activate_coach,
    coach_deletion_summary,
    deactivate_coach,
    delete_coach,
)
from .crm_services import sync_enrollment_to_crm_client
from .enrollment_services import notify_enrollment
from .forms import (
    CoachApplicationForm,
    CoachProfileForm,
    TrainingEnrollmentForm,
    TrainingForm,
)
from .geo import (
    MOSCOW_CITY,
    TrainingPlace,
    advertised_training_areas,
    courts_for_training_area,
    courts_for_training_city,
    filter_trainings_by_city,
    order_trainings_by_proximity,
    public_training_cities_label,
    resolve_training_list_geo,
)
from .models import (
    Coach,
    Training,
    TrainingEnrollment,
)

logger = logging.getLogger(__name__)


def _training_list_query(**params: str) -> str:
    """Собрать query string фильтров списка тренировок.

    Args:
        **params: Параметры фильтра. Пустые значения отбрасываются.

    Returns:
        str: Строка вида ``?area=yug`` либо пустая строка.
    """
    cleaned = {key: value for key, value in params.items() if value}
    encoded = urlencode(cleaned)
    return f"?{encoded}" if encoded else ""


def _visible_coaches():
    """Возвращает тренеров, доступных в публичном разделе."""
    return Coach.objects.filter(
        Q(is_active=True) | Q(trainings__is_active=True)
    ).distinct()


def _training_viewer_city(request: HttpRequest) -> str:
    """Вернуть город текущего пользователя для сортировки тренировок.

    Сначала берётся населённый пункт профиля игрока, затем город профиля
    тренера: тренер тоже смотрит общую ленту.

    Args:
        request: Текущий запрос.

    Returns:
        str: Населённый пункт или пустая строка для гостя.
    """
    if not request.user.is_authenticated:
        return ""
    player = getattr(request.user, "player", None)
    city = (getattr(player, "city", "") or "").strip()
    if city:
        return city
    coach = getattr(request.user, "coach", None)
    return (getattr(coach, "city", "") or "").strip()


def training_list(request):
    """Список тренировок. Доступен всем пользователям.

    Без фильтра показывает все опубликованные тренировки: сначала в городе
    пользователя, затем в ближайших городах. Выбранный город или район
    по-прежнему сужает список.
    """
    from apps.core.sports import Sport, parse_sport_filter, venue_sport_catalog_values

    skill_level = request.GET.get("level", "")
    training_type = request.GET.get("type", "")
    sport_filter = parse_sport_filter(request.GET.get("sport"))
    city_param = (request.GET.get("city") or "").strip()
    area_param = (request.GET.get("area") or "").strip()
    has_geo_filter = bool(city_param or area_param)
    areas = advertised_training_areas()
    geo = resolve_training_list_geo(
        city=city_param,
        area_slug=area_param,
        areas=areas,
    )
    district = geo.moscow_district
    district_slug = district.slug if district is not None else ""
    viewer_city = _training_viewer_city(request)

    trainings = Training.objects.filter(is_active=True).select_related(
        "coach__user__player"
    )
    sport_values = venue_sport_catalog_values(sport_filter)
    if sport_values is not None:
        trainings = trainings.filter(sport__in=sport_values)

    if skill_level:
        trainings = trainings.filter(skill_levels__contains=[skill_level])
    if training_type:
        # type_prices — словарь {type: price}, фильтруем по наличию ключа
        trainings = trainings.filter(type_prices__has_key=training_type)

    selected_place = None
    selected_courts = ()
    if has_geo_filter:
        trainings = filter_trainings_by_city(trainings, geo.city)
        if geo.show_moscow_zones:
            if district is not None:
                selected_place = district
                selected_courts = courts_for_training_area(district.slug, areas)
        else:
            selected_place = TrainingPlace(slug=geo.city, name=geo.city)
            selected_courts = courts_for_training_city(geo.city, areas)
    else:
        trainings = order_trainings_by_proximity(trainings, viewer_city)

    trainings = prioritize_catalog_trainings(
        trainings, geo.city if has_geo_filter else viewer_city
    )

    moscow_zones: list[dict[str, str | bool]] = []
    if geo.show_moscow_zones:
        for area in areas:
            if area.region != GeoRegion.MOSCOW:
                continue
            is_active = district is not None and district.slug == area.slug
            moscow_zones.append(
                {
                    "name": area.name,
                    "slug": area.slug,
                    "is_active": is_active,
                    "url": _training_list_query(
                        city=MOSCOW_CITY,
                        area="" if is_active else area.slug,
                        type=training_type,
                        level=skill_level,
                        sport=sport_filter,
                    ),
                }
            )

    context = {
        "trainings": trainings,
        "current_level": skill_level,
        "current_type": training_type,
        "current_sport": sport_filter,
        "sport_choices": Sport.choices,
        "current_city": geo.city if has_geo_filter else "",
        "current_area": district_slug,
        "show_moscow_zones": geo.show_moscow_zones,
        "selected_area": selected_place,
        "selected_courts": selected_courts,
        "training_cities_label": public_training_cities_label(areas),
        "moscow_zones": moscow_zones,
        "viewer_city": viewer_city,
        "show_feed_sections": not has_geo_filter,
    }
    return render(request, "training/list.html", context)


def training_detail(request, slug):
    """Страница тренировки. Доступна всем пользователям."""
    training = get_object_or_404(
        Training.objects.select_related("coach").prefetch_related("courts"),
        slug=slug,
        is_active=True,
    )
    return render(request, "training/detail.html", {"training": training})


def training_enroll(request, slug):
    """Запись на тренировку.

    Для авторизованных пользователей привязывает заявку к профилю игрока.
    Для неавторизованных создаёт анонимную заявку без привязки к игроку.
    """
    training = get_object_or_404(
        Training.objects.select_related("coach__user"),
        slug=slug,
        is_active=True,
    )

    player = None
    if request.user.is_authenticated:
        try:
            player = request.user.player
        except AttributeError:
            player = None

    if player is not None:
        from apps.core.sports import Sport, sport_code
        from apps.users.sport_rating import (
            padel_entry_complete,
            redirect_to_padel_strength,
        )

        if sport_code(training.sport) == Sport.PADEL and not padel_entry_complete(
            player
        ):
            return redirect_to_padel_strength(request)

    if request.method == "POST":
        form = TrainingEnrollmentForm(request.POST)
        if form.is_valid():
            enrollment = form.save(commit=False)
            enrollment.training = training
            if player is not None:
                enrollment.player = player
            enrollment.save()
            try:
                sync_enrollment_to_crm_client(enrollment)
            except Exception:
                loguru_logger.exception(
                    "Не удалось синхронизировать заявку {} с CRM клиентов",
                    enrollment.pk,
                )
            transaction.on_commit(lambda: notify_enrollment(enrollment.pk))
            messages.success(request, "Заявка на тренировку отправлена!")
            queue_metrika_goal(
                request,
                TRAINING_ENROLL_SUCCESS,
                {
                    "training_slug": training.slug,
                    "training_id": training.pk,
                },
            )
            return redirect("training_detail", slug=slug)
    else:
        initial = {}
        user = request.user
        if user.is_authenticated:
            if user.get_full_name():
                initial["full_name"] = user.get_full_name().strip()
            if player is not None and getattr(player, "telegram", None):
                initial["contact_method"] = TrainingEnrollmentForm.CONTACT_TELEGRAM
                initial["contact_value"] = player.telegram
            elif player is not None and getattr(player, "whatsapp", None):
                initial["contact_method"] = TrainingEnrollmentForm.CONTACT_WHATSAPP
                initial["contact_value"] = player.whatsapp
            elif user.email:
                initial["contact_method"] = TrainingEnrollmentForm.CONTACT_EMAIL
                initial["contact_value"] = user.email
        form = TrainingEnrollmentForm(initial=initial)

    return render(request, "training/enroll.html", {"training": training, "form": form})


@login_required_with_message(
    "Список тренеров доступен только для зарегистрированных пользователей."
)
def coach_list(request):
    """List of coaches. Только для авторизованных пользователей."""
    from apps.core.sports import parse_sport_filter, venue_sport_catalog_values

    city = (request.GET.get("city") or "").strip()
    sport_filter = parse_sport_filter(request.GET.get("sport"))

    coaches = _visible_coaches().select_related("user__player")
    sport_values = venue_sport_catalog_values(sport_filter)
    if sport_values is not None:
        coaches = coaches.filter(sport__in=sport_values)
    if city:
        coaches = filter_field_contains_ci(
            coaches, "city", city, annotation="_coach_list_city_l"
        )

    context = {
        "coaches": prioritize_catalog_coaches(coaches, city),
        "current_city": city,
        "current_sport": sport_filter,
    }
    return render(request, "training/coach_list.html", context)


@login_required
def coach_application_create(request):
    """Подача заявки «Стать тренером». Только для зарегистрированных пользователей."""
    if getattr(request.user, "coach", None):
        messages.info(request, "Вы уже тренер.")
        return redirect("my_trainings")

    if request.method == "POST":
        form = CoachApplicationForm(request.POST, request.FILES)
        if form.is_valid():
            app = form.save(commit=False)
            app.applicant_user = request.user
            app.save()
            from apps.core.telegram_notify import notify_coach_application

            notify_coach_application(app)
            messages.success(
                request,
                "Заявка отправлена. Мы рассмотрим её и свяжемся с вами. "
                "После одобрения вы появитесь в разделе «Наши тренеры».",
            )
            queue_metrika_goal(request, COACH_APPLICATION_SUCCESS)
            return redirect("coach_application_success")
    else:
        from apps.training.coach_defaults import coach_application_initial

        form = CoachApplicationForm(initial=coach_application_initial(request.user))

    return render(
        request,
        "training/coach_application_form.html",
        {"form": form},
    )


def coach_application_success(request):
    """Страница после успешной отправки заявки «Стать тренером»."""
    return render(request, "training/coach_application_success.html")


@login_required_with_message(
    "Информация о тренере доступна только для зарегистрированных пользователей."
)
def coach_detail(request, slug):
    """Coach detail page. Только для авторизованных пользователей."""
    coach = get_object_or_404(_visible_coaches(), slug=slug)
    trainings = coach.trainings.filter(is_active=True)
    return render(
        request, "training/coach_detail.html", {"coach": coach, "trainings": trainings}
    )


def _enrollment_contact_url(enrollment: TrainingEnrollment, method: str) -> str | None:
    """Вернуть URL для связи с клиентом (telegram, whatsapp, email) или ``None``."""
    if method == "telegram" and enrollment.telegram_url:
        return str(enrollment.telegram_url)
    if method == "whatsapp" and enrollment.whatsapp_url:
        return str(enrollment.whatsapp_url)
    if method == "email" and enrollment.email:
        return f"mailto:{enrollment.email}"
    return None


@login_required
def my_trainings(request: HttpRequest) -> HttpResponse:
    """Мои тренировки: для тренера — свои программы, сводка и заявки; для игрока — свои записи."""
    coach = _own_coach(request)
    try:
        player = getattr(request.user, "player", None)
    except Exception:
        player = None

    coach_trainings: list[Training] = []
    assigned_enrollments: list[TrainingEnrollment] = []
    my_enrollments: list[TrainingEnrollment] = []
    coach_stats: dict[str, int] = {
        "trainings_total": 0,
        "trainings_active": 0,
        "enrollments_total": 0,
        "pending_count": 0,
        "active_count": 0,
        "archive_count": 0,
        "delegated_count": 0,
    }

    enrollment_order = (
        Case(
            When(status=TrainingEnrollment.Status.PENDING, then=Value(0)),
            When(
                status__in=[
                    TrainingEnrollment.Status.CONTACTED,
                    TrainingEnrollment.Status.CONFIRMED,
                ],
                then=Value(1),
            ),
            default=Value(2),
            output_field=IntegerField(),
        ),
        "-created_at",
    )

    coach_access: CoachAccessStatus | None = None
    if coach is not None:
        coach_access = get_coach_access_status(coach)
        coach_trainings = list(
            Training.objects.filter(coach=coach)
            .prefetch_related(
                "courts",
                Prefetch(
                    "enrollments",
                    queryset=TrainingEnrollment.objects.filter(
                        assigned_coach=coach, assigned_at__isnull=False
                    )
                    .select_related("player__user", "desired_court")
                    .order_by(*enrollment_order),
                ),
            )
            .order_by("-is_active", "-created_at")
        )
        assigned_enrollments = list(
            TrainingEnrollment.objects.filter(
                assigned_coach=coach, assigned_at__isnull=False
            )
            .exclude(training__coach=coach)
            .select_related("training__coach", "player__user", "desired_court")
            .order_by(*enrollment_order)
        )

        all_coach_enrollments: list[TrainingEnrollment] = []
        for training_item in coach_trainings:
            item_enrollments = list(training_item.enrollments.all())
            training_item.pending_enrollments_count = sum(
                1
                for e in item_enrollments
                if e.status == TrainingEnrollment.Status.PENDING
            )
            training_item.active_enrollments_count = sum(
                1
                for e in item_enrollments
                if e.status
                in {
                    TrainingEnrollment.Status.CONTACTED,
                    TrainingEnrollment.Status.CONFIRMED,
                }
            )
            all_coach_enrollments.extend(item_enrollments)

        all_coach_enrollments.extend(assigned_enrollments)
        coach_stats = {
            "trainings_total": len(coach_trainings),
            "trainings_active": sum(1 for t in coach_trainings if t.is_active),
            "enrollments_total": len(all_coach_enrollments),
            "pending_count": sum(
                1
                for e in all_coach_enrollments
                if e.status == TrainingEnrollment.Status.PENDING
            ),
            "active_count": sum(
                1
                for e in all_coach_enrollments
                if e.status
                in {
                    TrainingEnrollment.Status.CONTACTED,
                    TrainingEnrollment.Status.CONFIRMED,
                }
            ),
            "archive_count": sum(
                1
                for e in all_coach_enrollments
                if e.status
                in {
                    TrainingEnrollment.Status.COMPLETED,
                    TrainingEnrollment.Status.CANCELLED,
                }
            ),
            "delegated_count": len(assigned_enrollments),
        }

    if player is not None:
        my_enrollments = list(
            TrainingEnrollment.objects.filter(player=player)
            .select_related("training__coach", "desired_court")
            .order_by("-created_at")
        )

    return render(
        request,
        "training/my_trainings.html",
        {
            "coach": coach,
            "coach_access": coach_access,
            "coach_trainings": coach_trainings,
            "my_enrollments": my_enrollments,
            "assigned_enrollments": assigned_enrollments,
            "coach_stats": coach_stats,
            "enrollment_statuses": TrainingEnrollment.Status.choices,
        },
    )


def _own_coach(request: HttpRequest) -> Coach | None:
    """Вернуть профиль тренера текущего пользователя или ``None``."""
    return cast(Coach | None, getattr(request.user, "coach", None))


@login_required
@require_http_methods(["GET", "POST"])
def coach_profile_edit(request: HttpRequest) -> HttpResponse:
    """Редактирование тренером собственного профиля."""
    coach = _own_coach(request)
    if coach is None:
        messages.error(request, "Доступно только тренерам.")
        return redirect("my_trainings")

    if request.method == "POST":
        form = CoachProfileForm(request.POST, request.FILES, instance=coach)
        if form.is_valid():
            form.save()
            messages.success(request, "Профиль тренера обновлён.")
            return redirect("my_trainings")
    else:
        form = CoachProfileForm(instance=coach)

    return render(
        request,
        "training/coach_profile_form.html",
        {"form": form, "coach": coach},
    )


@login_required
@require_POST
def coach_profile_activate(request: HttpRequest) -> HttpResponse:
    """Опубликовать свой профиль тренера."""
    coach = _own_coach(request)
    if coach is None:
        messages.error(request, "Доступно только тренерам.")
        return redirect("my_trainings")

    access = get_coach_access_status(coach)
    if not access.can_activate_profile:
        messages.warning(request, access.profile_block_reason)
        return redirect("my_trainings")

    activate_coach(coach)
    messages.success(
        request,
        "Профиль опубликован в разделе «Наши тренеры». "
        "Тренировки включаются отдельно в их настройках.",
    )
    return redirect("my_trainings")


@login_required
@require_POST
def coach_profile_deactivate(request: HttpRequest) -> HttpResponse:
    """Скрыть свой профиль тренера и снять тренировки с публикации."""
    coach = _own_coach(request)
    if coach is None:
        messages.error(request, "Доступно только тренерам.")
        return redirect("my_trainings")

    hidden = deactivate_coach(coach)
    text = "Профиль скрыт с сайта."
    if hidden:
        text += f" Снято с публикации тренировок: {hidden}."
    messages.success(request, text)
    return redirect("my_trainings")


@login_required
@require_http_methods(["GET", "POST"])
def coach_profile_delete(request: HttpRequest) -> HttpResponse:
    """Подтверждение и удаление своего профиля тренера."""
    coach = _own_coach(request)
    if coach is None:
        messages.error(request, "Доступно только тренерам.")
        return redirect("my_trainings")

    if request.method == "POST":
        delete_coach(coach)
        messages.success(request, "Профиль тренера удалён.")
        return redirect("my_trainings")

    return render(
        request,
        "training/coach_profile_confirm_delete.html",
        {"coach": coach, "summary": coach_deletion_summary(coach)},
    )


@login_required
@require_http_methods(["GET", "POST"])
def training_add(request):
    """Добавить тренировку (только тренер)."""
    coach = getattr(request.user, "coach", None)
    if not coach:
        messages.error(request, "Доступно только тренерам.")
        return redirect("my_trainings")

    if request.method == "POST":
        form = TrainingForm(request.POST, request.FILES)
        if form.is_valid():
            t = form.save(commit=False)
            t.coach = coach
            blocked_reason = ""
            if t.is_active:
                access = get_coach_access_status(coach)
                if not access.can_publish_training:
                    t.is_active = False
                    blocked_reason = access.training_block_reason
            t.slug = generate_unique_slug(
                model=Training,
                name=t.title,
                fallback="training",
            )
            t.save()
            form.save_m2m()
            if blocked_reason:
                messages.warning(
                    request,
                    f"Тренировка «{t.title}» сохранена как скрытая. {blocked_reason}",
                )
            else:
                messages.success(request, f"Тренировка «{t.title}» создана.")
            return redirect("my_trainings")
    else:
        from apps.core.sports import sport_codes_from_venue

        initial: dict[str, object] = {
            "sports": sport_codes_from_venue(coach.sport),
        }
        if coach.city:
            initial["city"] = coach.city
        form = TrainingForm(initial=initial)

    return render(
        request,
        "training/training_form.html",
        {"form": form, "training": None},
    )


@login_required
@require_http_methods(["GET", "POST"])
def training_edit(request, pk):
    """Редактировать тренировку (только свой, тренер)."""
    coach = getattr(request.user, "coach", None)
    if not coach:
        messages.error(request, "Доступно только тренерам.")
        return redirect("my_trainings")

    training = get_object_or_404(Training, pk=pk)
    if training.coach_id != coach.id:
        messages.error(request, "Нельзя редактировать чужую тренировку.")
        return redirect("my_trainings")

    if request.method == "POST":
        form = TrainingForm(request.POST, request.FILES, instance=training)
        if form.is_valid():
            wants_active = bool(form.cleaned_data.get("is_active"))
            blocked_reason = ""
            if wants_active:
                access = get_coach_access_status(
                    coach, excluding_training_id=training.pk
                )
                if not access.can_publish_training:
                    blocked_reason = access.training_block_reason
            if blocked_reason:
                updated = form.save(commit=False)
                updated.is_active = False
                updated.save()
                form.save_m2m()
                messages.warning(
                    request,
                    f"Изменения сохранены, но тренировка оставлена скрытой. {blocked_reason}",
                )
            else:
                form.save()
                messages.success(request, "Тренировка обновлена.")
            return redirect("my_trainings")
    else:
        form = TrainingForm(instance=training)

    return render(
        request,
        "training/training_form.html",
        {"form": form, "training": training},
    )


@never_cache
@login_required
@require_safe
def enrollment_detail(request: HttpRequest, pk: int) -> HttpResponse:
    """Показывает назначенному тренеру данные заявки и контакты без перенаправления."""
    enrollment = get_object_or_404(
        TrainingEnrollment.objects.select_related(
            "training", "desired_court", "player__user"
        ),
        pk=pk,
        assigned_coach__user_id=request.user.pk,
        assigned_at__isnull=False,
    )
    phone = normalize_russian_phone(enrollment.whatsapp)
    response = render(
        request,
        "training/enrollment_detail.html",
        {
            "enrollment": enrollment,
            "telegram": enrollment.telegram.strip(),
            "whatsapp": enrollment.whatsapp.strip(),
            "email": enrollment.email.strip(),
            "phone_url": f"tel:{phone}" if phone else None,
        },
    )
    response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    response["Referrer-Policy"] = "no-referrer"
    return response


@login_required
def enrollment_contact(request: HttpRequest, pk: int, method: str) -> HttpResponse:
    """Связаться с клиентом (Telegram/WhatsApp/Email). Редирект + фиксация даты связи."""
    coach = _own_coach(request)
    if not coach:
        messages.error(request, "Доступно только тренерам.")
        return redirect("my_trainings")

    enrollment = get_object_or_404(
        TrainingEnrollment.objects.select_related("training"),
        pk=pk,
    )
    if enrollment.assigned_at is None or enrollment.assigned_coach_id != coach.id:
        messages.error(request, "Нет доступа к этой заявке.")
        return redirect("my_trainings")

    url = _enrollment_contact_url(enrollment, method)
    if not url:
        messages.error(request, "Контакт недоступен.")
        return redirect("my_trainings")

    update_fields = ["updated_at"]
    if enrollment.status == TrainingEnrollment.Status.PENDING:
        enrollment.status = TrainingEnrollment.Status.CONTACTED
        update_fields.append("status")
    if enrollment.contacted_at is None:
        enrollment.contacted_at = timezone.now()
        update_fields.append("contacted_at")
    enrollment.save(update_fields=update_fields)

    return redirect(url)


@login_required
@require_POST
def enrollment_update_status(request: HttpRequest, pk: int) -> HttpResponse:
    """Обновить рабочий статус заявки назначенным тренером из личного кабинета."""
    coach = _own_coach(request)
    if coach is None:
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse(
                {"ok": False, "error": "Доступно только тренерам."}, status=403
            )
        messages.error(request, "Доступно только тренерам.")
        return redirect("my_trainings")

    enrollment = get_object_or_404(
        TrainingEnrollment.objects.select_related("training"),
        pk=pk,
    )
    if enrollment.assigned_at is None or enrollment.assigned_coach_id != coach.id:
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse(
                {"ok": False, "error": "Нет доступа к этой заявке."}, status=403
            )
        messages.error(request, "Нет доступа к этой заявке.")
        return redirect("my_trainings")

    new_status = (request.POST.get("status") or "").strip()
    valid_statuses = set(TrainingEnrollment.Status.values)
    if new_status not in valid_statuses:
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse(
                {"ok": False, "error": "Некорректный статус заявки."}, status=400
            )
        messages.error(request, "Некорректный статус заявки.")
        return redirect("my_trainings")

    enrollment.status = new_status
    enrollment.save(update_fields=["status", "updated_at"])
    loguru_logger.info(
        "Тренер {} обновил статус заявки {} на {}",
        coach.pk,
        enrollment.pk,
        enrollment.status,
    )

    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        local_contacted = (
            timezone.localtime(enrollment.contacted_at)
            if enrollment.contacted_at is not None
            else None
        )
        return JsonResponse(
            {
                "ok": True,
                "status": enrollment.status,
                "status_display": enrollment.get_status_display(),
                "filter_group": enrollment.status_filter_group,
                "contacted_at_iso": (
                    local_contacted.isoformat() if local_contacted else ""
                ),
                "contacted_at_display": (
                    local_contacted.strftime("%d.%m.%Y %H:%M")
                    if local_contacted
                    else ""
                ),
            }
        )

    messages.success(
        request,
        f"Статус заявки №{enrollment.pk} изменён: «{enrollment.get_status_display()}».",
    )
    return redirect(f"{reverse('my_trainings')}#enrollment-{enrollment.pk}")


@login_required
@require_POST
def enrollment_delete(request, pk):
    """Удалить свою заявку на тренировку."""
    try:
        player = request.user.player
    except Exception:
        messages.error(request, "Профиль игрока не найден.")
        return redirect("my_trainings")

    enrollment = get_object_or_404(TrainingEnrollment, pk=pk)
    if enrollment.player_id != player.id:
        messages.error(request, "Нельзя удалить чужую заявку.")
        return redirect("my_trainings")

    training_title = enrollment.training.title
    enrollment.delete()
    messages.success(request, f"Заявка на «{training_title}» удалена.")
    return redirect("my_trainings")
