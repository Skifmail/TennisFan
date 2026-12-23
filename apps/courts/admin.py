"""
Courts admin configuration.
"""

import logging
from typing import Any, cast

from django.conf import settings
from django.contrib import admin, messages
from django.db.models import Count, Q
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html

from .discovery.base import DISCOVERY_MAX_START_PAGE, DISCOVERY_PAGE_SIZE
from .discovery.pipeline import (
    get_default_discovery_provider,
    import_candidate_to_court,
    start_discovery_run_async,
)
from .discovery.twogis_search import TWOGIS_DEMO_MAX_PAGE
from .forms import (
    CourtAdminForm,
    CourtApplicationAdminForm,
    CourtDiscoveryCandidateAdminForm,
)
from .geocoder import _normalize_address_for_geocode, geocode_address
from .models import (
    Court,
    CourtApplication,
    CourtApplicationStatus,
    CourtAvailabilitySlot,
    CourtDiscoveryCandidate,
    CourtDiscoveryCandidateStatus,
    CourtDiscoveryProvider,
    CourtDiscoveryRun,
    CourtDiscoveryRunStatus,
    CourtPhoto,
    CourtRating,
    CourtScheduleSource,
)
from .schedule.detector import detect_schedule_sources_for_url
from .schedule.sync import sync_all_sources
from .surfaces import CourtSurface

logger = logging.getLogger(__name__)


def _get_geocoder_api_key() -> str:
    """API-ключ для Geocoder: отдельный или общий с картами."""
    return (
        getattr(settings, "YANDEX_GEOCODER_API_KEY", None)
        or getattr(settings, "YANDEX_MAPS_API_KEY", "")
        or ""
    )


def _get_geocoder_referer() -> str:
    """Referer для запросов к Yandex Geocoder (если у ключа ограничение по Referer)."""
    return str(getattr(settings, "YANDEX_GEOCODER_REFERER", "") or "")


def _geocode_court(court: Court) -> bool:
    """Получить координаты корта по адресу через Yandex Geocoder. Возвращает True, если координаты установлены."""
    full_address = _normalize_address_for_geocode(court.city or "", court.address or "")
    if not full_address.replace(",", "").strip():
        return False
    api_key = _get_geocoder_api_key()
    referer = _get_geocoder_referer()
    lat, lon = geocode_address(
        full_address,
        api_key=api_key or "",
        referer=referer or None,
        hint_city=(court.city or "").strip() or None,
    )
    if lat is None or lon is None:
        return False
    court.latitude = lat
    court.longitude = lon
    return True


def _should_geocode_on_save(
    court: Court,
    *,
    changed_data: list[str],
    change: bool,
) -> bool:
    """Нужно ли запросить координаты при сохранении корта в админке.

    Геокодируем, если координат нет, или если сменили город/адрес и координаты
    при этом не правили вручную. Иначе устаревшая точка (часто центр Москвы)
    остаётся на карте после правки адреса.
    """
    if not (court.address or "").strip():
        return False
    coords_missing = court.latitude is None or court.longitude is None
    if coords_missing:
        return True
    if not change:
        return False
    changed = set(changed_data)
    address_changed = bool({"city", "address"} & changed)
    coords_manual = bool({"latitude", "longitude"} & changed)
    return address_changed and not coords_manual


class CourtPhotoInline(admin.TabularInline):
    """Дополнительные фото корта (до 4 штук, вместе с основным фото — до 5)."""

    model = CourtPhoto
    extra = 0
    max_num = 4


class CourtScheduleSourceInline(admin.TabularInline):
    """Источники онлайн-расписания (виджеты бронирования) площадки."""

    model = CourtScheduleSource
    extra = 0
    fields = (
        "name",
        "provider",
        "external_id",
        "booking_url",
        "is_indoor",
        "surface_label",
        "is_enabled",
        "last_synced_at",
        "last_slots_count",
        "last_error",
    )
    readonly_fields = ("last_synced_at", "last_slots_count", "last_error")


class CourtSurfaceListFilter(admin.SimpleListFilter):
    """Фильтр списка кортов по каноническому покрытию."""

    title = "Покрытие"
    parameter_name = "surface_code"

    def lookups(self, request, model_admin):
        return CourtSurface.choices

    def queryset(self, request, queryset):
        value = self.value()
        if not value:
            return queryset
        from .surfaces import filter_courts_by_surfaces

        return filter_courts_by_surfaces(queryset, [value])


class CourtCityListFilter(admin.SimpleListFilter):
    """Фильтр кортов по городам: поиск по названию и выбор нескольких городов."""

    title = "Населённый пункт"
    parameter_name = "city"
    template = "admin/courts/city_filter.html"

    def __init__(self, request, params, model, model_admin) -> None:
        super().__init__(request, params, model, model_admin)
        self.selected_cities: list[str] = [
            city for city in request.GET.getlist(self.parameter_name) if city
        ]
        query = request.GET.copy()
        query.pop(self.parameter_name, None)
        # При смене фильтра возвращаемся на первую страницу списка.
        query.pop("p", None)
        self.hidden_params: list[tuple[str, str]] = [
            (key, value) for key, values in query.lists() for value in values
        ]
        self.reset_url: str = (
            f"{request.path}?{query.urlencode()}" if query else request.path
        )

    def lookups(self, request, model_admin):
        """Список городов, которые реально встречаются у кортов."""
        cities = (
            Court.objects.exclude(city="")
            .exclude(city__isnull=True)
            .order_by("city")
            .values_list("city", flat=True)
            .distinct()
        )
        return [(city, city) for city in cities]

    def choices(self, changelist):
        """Стандартный список ссылок не нужен: шаблон рисует свой виджет."""
        return []

    def queryset(self, request, queryset):
        if not self.selected_cities:
            return queryset
        return queryset.filter(city__in=self.selected_cities)


@admin.register(Court)
class CourtAdmin(admin.ModelAdmin):
    """Admin for Court model."""

    form = CourtAdminForm

    class Media:
        js = (
            "js/city_autocomplete.js",
            "js/admin_court_form.js",
            "js/admin_court_surfaces.js",
        )
        css = {"all": ("css/admin_court_surfaces.css",)}

    inlines = [CourtPhotoInline, CourtScheduleSourceInline]

    list_display = (
        "name",
        "city",
        "geo_area",
        "surface",
        "courts_count",
        "is_indoor",
        "is_outdoor",
        "price_per_hour",
        "is_active",
    )
    list_filter = (
        "venue_sport",
        "region",
        "geo_area",
        CourtCityListFilter,
        CourtSurfaceListFilter,
        "is_indoor",
        "is_outdoor",
        "has_lighting",
        "racket_rental",
        "has_training",
        "is_active",
    )
    search_fields = ("name", "city", "address")
    list_editable = ("is_active",)
    # Не используем prepopulated_fields: для кириллицы JS оставляет slug пустым,
    # форма падает с «Обязательное поле», а загруженные фото при этом пропадают.
    actions = [
        "geocode_selected_courts",
        "detect_schedule_sources_for_selected_courts",
        "sync_schedules_for_selected_courts",
    ]

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "name",
                    "slug",
                    "city",
                    "address",
                    "district",
                    "region",
                    "geo_area",
                    "description",
                ),
                "description": (
                    "URL (slug) можно оставить пустым — подставится из названия. "
                    "Для карты: в «Населённый пункт» только город (например: Сочи), "
                    "в «Адрес» — улица и дом без повторения города."
                ),
            },
        ),
        (
            "Характеристики",
            {
                "fields": (
                    "venue_sport",
                    "has_glass_walls",
                    "padel_surfaces",
                    "indoor_surfaces",
                    "outdoor_surfaces",
                    "courts_count",
                    "has_lighting",
                    "is_indoor",
                    "is_outdoor",
                )
            },
        ),
        (
            "Особенности",
            {
                "fields": (
                    "sells_balls",
                    "sells_water",
                    "multiple_payment_methods",
                    "racket_rental",
                    "has_parking",
                    "racket_stringing",
                    "has_training",
                )
            },
        ),
        ("Контакты", {"fields": ("phone", "working_hours", "whatsapp", "website")}),
        (
            "Карта",
            {
                "fields": ("latitude", "longitude"),
                "description": "Координаты подставляются по адресу при сохранении (Yandex Geocoder). Либо укажите вручную или действие «Получить координаты по адресу» в списке кортов.",
            },
        ),
        (
            "Цена и фото",
            {
                "fields": (
                    "price_per_hour",
                    "rental_price_min",
                    "rental_price_max",
                    "image",
                ),
                "description": (
                    "Сначала заполните все поля и нажмите «Сохранить», фото добавьте "
                    "через «Изменить» — так надёжнее. Если всё же грузите фото сразу: "
                    "выбирайте файлы в самом конце, прямо перед «Сохранить»."
                ),
            },
        ),
        ("Статус", {"fields": ("is_active",)}),
    )

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        """Показать понятное сообщение, если сохранение упало на валидации (фото сбросятся)."""
        response = super().changeform_view(request, object_id, form_url, extra_context)
        if request.method == "POST" and hasattr(response, "context_data"):
            adminform = (response.context_data or {}).get("adminform")
            form = getattr(adminform, "form", None)
            if form is not None and form.errors:
                messages.error(
                    request,
                    "Корт не сохранён из‑за ошибок в форме (смотрите красные подписи у полей). "
                    "Файлы фото браузер не возвращает после ошибки — выберите их заново "
                    "или сначала сохраните корт без фото.",
                )
        return response

    def save_model(self, request, obj, form, change):
        changed_data = list(getattr(form, "changed_data", []) or [])
        should_geocode = _should_geocode_on_save(
            obj, changed_data=changed_data, change=change
        )
        geocoded = False
        if should_geocode:
            geocoded = _geocode_court(obj)
        super().save_model(request, obj, form, change)
        if not should_geocode:
            return
        if geocoded:
            self.message_user(
                request,
                "Координаты получены по адресу и сохранены.",
                messages.SUCCESS,
            )
        else:
            self.message_user(
                request,
                "Не удалось получить координаты по адресу. Проверьте адрес или укажите координаты вручную.",
                messages.WARNING,
            )

    def _run_detect_and_sync_for_court(self, request, court: Court) -> None:
        """Найти виджеты бронирования по сайту корта и сразу загрузить слоты."""
        website = (court.website or "").strip()
        created = 0
        existing = 0
        unsupported = 0

        if website:
            detected = detect_schedule_sources_for_url(website)
            for item in detected:
                if not item.supported:
                    unsupported += 1
                    continue
                _, was_created = CourtScheduleSource.objects.get_or_create(
                    court=court,
                    provider=item.provider,
                    external_id=item.external_id,
                    defaults={
                        "booking_url": item.booking_url,
                        "config": item.config,
                        "is_enabled": True,
                    },
                )
                if was_created:
                    created += 1
                else:
                    existing += 1
        elif not court.schedule_sources.filter(is_enabled=True).exists():
            self.message_user(
                request,
                "У корта не указан сайт — заполните поле «Сайт» или добавьте источник расписания вручную.",
                messages.WARNING,
            )
            return

        results = sync_all_sources(court_ids=[court.pk], max_workers=2)
        if not results:
            self.message_user(
                request,
                f"Сайт проверен, поддерживаемых виджетов бронирования не найдено "
                f"(неподдерживаемых: {unsupported}).",
                messages.INFO,
            )
            return

        ok_count = sum(1 for r in results if r.ok)
        err_count = len(results) - ok_count
        slots_count = sum(r.slots_count for r in results if r.ok)
        if err_count:
            self.message_user(
                request,
                f"Источники расписания: создано {created}, уже было {existing}. "
                f"Синхронизировано {ok_count}/{len(results)}, слотов: {slots_count}, ошибок: {err_count}.",
                messages.WARNING,
            )
        else:
            self.message_user(
                request,
                f"Онлайн-расписание подключено и обновлено: новых источников {created}, "
                f"активных {ok_count}, свободных слотов {slots_count}.",
                messages.SUCCESS,
            )

    def response_add(self, request, obj, post_url_continue=None):
        """Обработать кнопку «Сохранить и найти расписание» при создании корта."""
        if "_save_and_detect_schedule" in request.POST:
            self._run_detect_and_sync_for_court(request, obj)
            return HttpResponseRedirect(
                reverse("admin:courts_court_change", args=[obj.pk])
            )
        return super().response_add(request, obj, post_url_continue=post_url_continue)

    def response_change(self, request, obj):
        """Обработать кнопку «Сохранить и найти расписание» при редактировании корта."""
        if "_save_and_detect_schedule" in request.POST:
            self._run_detect_and_sync_for_court(request, obj)
            return HttpResponseRedirect(
                reverse("admin:courts_court_change", args=[obj.pk])
            )
        return super().response_change(request, obj)

    @admin.action(description="Получить координаты по адресу")
    def geocode_selected_courts(self, request, queryset):
        ok = 0
        for court in queryset:
            if court.address and _geocode_court(court):
                court.save(update_fields=["latitude", "longitude"])
                ok += 1
        if ok:
            messages.success(request, f"Координаты получены для {ok} кортов.")
        else:
            messages.warning(
                request,
                "Не удалось получить координаты (проверьте адреса или ключ API).",
            )

    @admin.action(description="Определить виджет расписания по сайту")
    def detect_schedule_sources_for_selected_courts(self, request, queryset):
        """Просканировать сайты выбранных кортов и добавить поддерживаемые виджеты."""
        checked = 0
        created = 0
        existing = 0
        unsupported = 0
        for court in queryset.exclude(website=""):
            checked += 1
            detected = detect_schedule_sources_for_url(court.website)
            for item in detected:
                if not item.supported:
                    unsupported += 1
                    continue
                _, was_created = CourtScheduleSource.objects.get_or_create(
                    court=court,
                    provider=item.provider,
                    external_id=item.external_id,
                    defaults={
                        "booking_url": item.booking_url,
                        "config": item.config,
                        "is_enabled": True,
                    },
                )
                if was_created:
                    created += 1
                else:
                    existing += 1
        if created:
            messages.success(
                request,
                f"Проверено сайтов: {checked}. Создано источников расписания: {created} "
                f"(уже были: {existing}, неподдерживаемых виджетов: {unsupported}).",
            )
        else:
            messages.info(
                request,
                f"Проверено сайтов: {checked}. Новых поддерживаемых виджетов не добавлено "
                f"(уже были: {existing}, неподдерживаемых: {unsupported}).",
            )

    @admin.action(description="Синхронизировать онлайн-расписание")
    def sync_schedules_for_selected_courts(self, request, queryset):
        """Немедленно обновить свободные слоты для выбранных кортов."""
        court_ids = list(queryset.values_list("pk", flat=True))
        results = sync_all_sources(court_ids=court_ids, max_workers=4)
        if not results:
            messages.warning(
                request,
                "У выбранных кортов нет включённых источников онлайн-расписания.",
            )
            return
        ok_count = sum(1 for r in results if r.ok)
        err_count = len(results) - ok_count
        slots_count = sum(r.slots_count for r in results if r.ok)
        if err_count:
            messages.warning(
                request,
                f"Обновлено источников: {ok_count}/{len(results)}, слотов: {slots_count}, "
                f"ошибок: {err_count}. Подробности в карточке источника.",
            )
        else:
            messages.success(
                request,
                f"Расписание обновлено: источников {ok_count}, свободных слотов {slots_count}.",
            )


@admin.action(description="Одобрить и добавить корт на сайт")
def approve_court_applications(modeladmin, request, queryset):
    pending = queryset.filter(status=CourtApplicationStatus.PENDING)
    ok = 0
    err = 0
    for app in pending:
        try:
            app.approve_and_create_court()
            ok += 1
        except Exception as e:
            logger.exception("Ошибка одобрения заявки %s: %s", app.pk, e)
            err += 1
    if ok:
        messages.success(request, f"Одобрено заявок: {ok}. Корты добавлены на сайт.")
    if err:
        messages.error(request, f"Не удалось одобрить заявок: {err}. См. лог.")


@admin.action(description="Отклонить заявки")
def reject_court_applications(modeladmin, request, queryset):
    pending = list(queryset.filter(status=CourtApplicationStatus.PENDING))
    updated = 0
    for app in pending:
        app.status = CourtApplicationStatus.REJECTED
        app.save(update_fields=["status", "updated_at"])
        updated += 1
        try:
            from apps.core.email_service import send_court_application_decision_email

            send_court_application_decision_email(app, approved=False)
        except Exception:
            logger.exception(
                "send_court_application_decision_email failed | application=%s",
                app.pk,
            )
    if updated:
        messages.success(request, f"Отклонено заявок: {updated}.")


@admin.register(CourtApplication)
class CourtApplicationAdmin(admin.ModelAdmin):
    """Заявки на добавление корта. Одобренные превращаются в Court."""

    list_display = (
        "name",
        "city",
        "applicant_name",
        "applicant_email",
        "status_badge",
        "court_link",
        "created_at",
    )
    list_filter = ("status", "city")
    search_fields = ("name", "city", "address", "applicant_name", "applicant_email")
    list_display_links = ("name",)
    actions = [approve_court_applications, reject_court_applications]
    readonly_fields = ("status", "court", "created_at", "updated_at")
    form = CourtApplicationAdminForm

    class Media:
        js = ("js/city_autocomplete.js", "js/admin_court_surfaces.js")
        css = {"all": ("css/admin_court_surfaces.css",)}

    fieldsets = (
        (
            "Заявитель",
            {"fields": ("applicant_name", "applicant_email", "applicant_phone")},
        ),
        (None, {"fields": ("name", "city", "address", "description")}),
        (
            "Характеристики",
            {
                "fields": (
                    "venue_sport",
                    "has_glass_walls",
                    "padel_surfaces",
                    "indoor_surfaces",
                    "outdoor_surfaces",
                    "courts_count",
                    "has_lighting",
                    "is_indoor",
                    "is_outdoor",
                )
            },
        ),
        ("Контакты корта", {"fields": ("phone", "whatsapp", "website")}),
        ("Карта", {"fields": ("latitude", "longitude")}),
        ("Цена и фото", {"fields": ("price_per_hour", "image")}),
        ("Статус", {"fields": ("status", "court", "created_at", "updated_at")}),
    )

    def status_badge(self, obj):
        colors = {
            CourtApplicationStatus.PENDING: "#f0ad4e",
            CourtApplicationStatus.APPROVED: "#5cb85c",
            CourtApplicationStatus.REJECTED: "#d9534f",
        }
        c = colors.get(obj.status, "#999")
        return format_html(
            '<span style="background: {}; color: #fff; padding: 2px 8px; border-radius: 4px;">{}</span>',
            c,
            obj.get_status_display(),
        )

    status_badge.short_description = "Статус"

    def court_link(self, obj):
        if not obj.court_id:
            return "—"
        return format_html(
            '<a href="{}">{}</a>',
            f"/admin/courts/court/{obj.court_id}/change/",
            obj.court.name,
        )

    court_link.short_description = "Корт на сайте"


@admin.register(CourtRating)
class CourtRatingAdmin(admin.ModelAdmin):
    list_display = ("court", "user", "score", "updated_at")
    list_filter = ("score",)
    search_fields = ("court__name", "user__email")
    raw_id_fields = ("court", "user")


@admin.register(CourtScheduleSource)
class CourtScheduleSourceAdmin(admin.ModelAdmin):
    """Управление источниками онлайн-расписания кортов (FindSport, VivaCRM, YCLIENTS, Reservi, S3 Booking)."""

    list_display = (
        "court",
        "name",
        "provider",
        "external_id",
        "is_enabled",
        "last_slots_count",
        "last_synced_at",
        "sync_status_badge",
    )
    list_filter = ("provider", "is_enabled", "court__city")
    search_fields = (
        "court__name",
        "court__city",
        "name",
        "external_id",
        "booking_url",
    )
    raw_id_fields = ("court",)
    list_editable = ("is_enabled",)
    readonly_fields = (
        "last_synced_at",
        "last_slots_count",
        "last_error",
        "created_at",
        "updated_at",
    )
    actions = ["sync_selected_sources"]

    fieldsets = (
        (
            "Подключение виджета",
            {
                "fields": (
                    "court",
                    "name",
                    "provider",
                    "external_id",
                    "booking_url",
                    "config",
                    "is_enabled",
                )
            },
        ),
        (
            "Переопределение метаданных слотов",
            {"fields": ("is_indoor", "surface_label")},
        ),
        (
            "Состояние синхронизации",
            {
                "fields": (
                    "last_synced_at",
                    "last_slots_count",
                    "last_error",
                    "created_at",
                    "updated_at",
                )
            },
        ),
    )

    @admin.display(description="Статус")
    def sync_status_badge(self, obj: CourtScheduleSource) -> str:
        """Цветовой индикатор статуса последней синхронизации."""
        if obj.last_error:
            color, label = "#d9534f", "Ошибка"
        elif obj.last_synced_at:
            color, label = "#5cb85c", "OK"
        else:
            color, label = "#777", "Ожидает"
        return cast(
            str,
            format_html(
                '<span style="background:{};color:#fff;padding:2px 8px;border-radius:4px;">{}</span>',
                color,
                label,
            ),
        )

    @admin.action(description="Синхронизировать выбранные источники")
    def sync_selected_sources(self, request, queryset) -> None:
        """Обновить кэш слотов для выбранных источников."""
        source_ids = list(queryset.values_list("pk", flat=True))
        results = sync_all_sources(source_ids=source_ids, max_workers=4)
        if not results:
            messages.warning(
                request,
                "Среди выбранных нет активных включённых источников.",
            )
            return
        ok_count = sum(1 for r in results if r.ok)
        err_count = len(results) - ok_count
        slots_count = sum(r.slots_count for r in results if r.ok)
        if err_count:
            messages.warning(
                request,
                f"Синхронизировано {ok_count}/{len(results)}, слотов: {slots_count}, "
                f"ошибок: {err_count}.",
            )
        else:
            messages.success(
                request,
                f"Синхронизировано источников: {ok_count}, слотов: {slots_count}.",
            )


@admin.register(CourtAvailabilitySlot)
class CourtAvailabilitySlotAdmin(admin.ModelAdmin):
    """Просмотр кэшированных свободных слотов кортов (только чтение)."""

    list_display = (
        "court",
        "date",
        "start_time_display",
        "max_duration_minutes",
        "court_label",
        "price",
        "is_indoor",
        "source",
        "synced_at",
    )
    list_filter = ("date", "is_indoor", "source__provider", "court__city")
    search_fields = ("court__name", "court_label")
    raw_id_fields = ("court", "source")
    date_hierarchy = "date"
    ordering = ("date", "start_minute", "court__name")

    @admin.display(description="Начало", ordering="start_minute")
    def start_time_display(self, obj: CourtAvailabilitySlot) -> str:
        """Время начала слота в формате ЧЧ:ММ."""
        return obj.start_time_label

    def has_add_permission(self, request) -> bool:
        """Слоты заполняются автоматически при синхронизации."""
        return False


def _normalize_city_from_catalog(raw_city: str) -> str:
    """Привести введённый город к каноническому названию из справочника, если есть точное совпадение."""
    cleaned = (raw_city or "").strip()
    if not cleaned:
        return ""
    from apps.core.models import City
    from apps.core.text_search import filter_field_contains_ci

    cleaned_cf = cleaned.casefold()
    matches = filter_field_contains_ci(
        City.objects.all(),
        "name",
        cleaned,
        annotation="_cd_city_l",
    )[:25]
    for item in matches:
        label = str(item.display_label())
        if label.casefold() == cleaned_cf or str(item.name).casefold() == cleaned_cf:
            return label
    return cleaned


def _build_discovery_nav_context() -> dict[str, Any]:
    """Собрать сводку статусов API, запусков и кандидатов для шапки автопоиска кортов."""
    from apps.core.gigachat import GigaChatClient
    from apps.courts.discovery.twogis_search import get_twogis_api_key
    from apps.courts.discovery.yandex_search import get_yandex_search_api_key

    gigachat_client = GigaChatClient()
    twogis_configured = bool(get_twogis_api_key())
    yandex_configured = bool(get_yandex_search_api_key())
    run_stats = CourtDiscoveryRun.objects.aggregate(
        total_runs=Count("id"),
        running_runs=Count(
            "id",
            filter=Q(
                status__in=[
                    CourtDiscoveryRunStatus.PENDING,
                    CourtDiscoveryRunStatus.RUNNING,
                ]
            ),
        ),
        completed_runs=Count(
            "id",
            filter=Q(status=CourtDiscoveryRunStatus.COMPLETED),
        ),
        failed_runs=Count(
            "id",
            filter=Q(status=CourtDiscoveryRunStatus.FAILED),
        ),
    )
    cand_stats = CourtDiscoveryCandidate.objects.aggregate(
        total_candidates=Count("id"),
        ready_count=Count(
            "id",
            filter=Q(status=CourtDiscoveryCandidateStatus.READY),
        ),
        needs_review_count=Count(
            "id",
            filter=Q(status=CourtDiscoveryCandidateStatus.NEEDS_REVIEW),
        ),
        duplicate_count=Count(
            "id",
            filter=Q(status=CourtDiscoveryCandidateStatus.DUPLICATE),
        ),
        imported_count=Count(
            "id",
            filter=Q(status=CourtDiscoveryCandidateStatus.IMPORTED),
        ),
    )
    ready_count = int(cand_stats["ready_count"] or 0)
    needs_review_count = int(cand_stats["needs_review_count"] or 0)
    return {
        "twogis_configured": twogis_configured,
        "yandex_configured": yandex_configured,
        "any_search_configured": twogis_configured or yandex_configured,
        "default_provider": get_default_discovery_provider(),
        "gigachat_configured": gigachat_client.is_configured,
        "gigachat_model": gigachat_client.model,
        "total_runs": int(run_stats["total_runs"] or 0),
        "running_runs": int(run_stats["running_runs"] or 0),
        "completed_runs": int(run_stats["completed_runs"] or 0),
        "failed_runs": int(run_stats["failed_runs"] or 0),
        "total_candidates": int(cand_stats["total_candidates"] or 0),
        "ready_count": ready_count,
        "needs_review_count": needs_review_count,
        "pending_candidates": ready_count + needs_review_count,
        "duplicate_count": int(cand_stats["duplicate_count"] or 0),
        "imported_count": int(cand_stats["imported_count"] or 0),
        "schedule_sources_count": CourtScheduleSource.objects.filter(
            is_enabled=True
        ).count(),
        "active_courts_count": Court.objects.filter(is_active=True).count(),
    }


@admin.register(CourtDiscoveryRun)
class CourtDiscoveryRunAdmin(admin.ModelAdmin):
    """Запуск и история автоматического поиска кортов по городам."""

    change_list_template = "admin/courts/courtdiscoveryrun/change_list.html"
    change_form_template = "admin/courts/courtdiscoveryrun/change_form.html"

    class Media:
        js = ("js/city_autocomplete.js", "js/admin_court_discovery.js")

    list_display = (
        "id",
        "city",
        "provider_badge",
        "venue_sport",
        "status_badge",
        "pagination_badge",
        "progress_display",
        "created_count",
        "skipped_existing_count",
        "duplicate_count",
        "use_llm",
        "candidates_link",
        "created_at",
    )
    list_filter = (
        "status",
        "provider",
        "venue_sport",
        "skip_existing",
        "has_more_pages",
        "use_llm",
    )
    search_fields = ("city", "error_message", "pagination_note")
    readonly_fields = (
        "status",
        "total_found",
        "processed_count",
        "created_count",
        "skipped_existing_count",
        "duplicate_count",
        "pages_fetched",
        "last_page",
        "next_page",
        "has_more_pages",
        "pagination_note",
        "error_message",
        "started_by",
        "created_at",
        "finished_at",
    )
    fieldsets = (
        (
            "Параметры поиска",
            {
                "fields": (
                    "city",
                    "provider",
                    "venue_sport",
                    "max_results",
                    "start_page",
                    "skip_existing",
                    "use_llm",
                )
            },
        ),
        (
            "Результаты и пагинация",
            {
                "fields": (
                    "status",
                    "total_found",
                    "processed_count",
                    "created_count",
                    "skipped_existing_count",
                    "duplicate_count",
                    "pages_fetched",
                    "last_page",
                    "next_page",
                    "has_more_pages",
                    "pagination_note",
                    "error_message",
                )
            },
        ),
        (
            "Служебная информация",
            {
                "fields": (
                    "started_by",
                    "created_at",
                    "finished_at",
                )
            },
        ),
    )

    def get_urls(self):
        from django.urls import path

        urls = super().get_urls()
        custom = [
            path(
                "start/",
                self.admin_site.admin_view(self.start_search_view),
                name="courts_courtdiscoveryrun_start",
            ),
        ]
        return custom + urls

    def changelist_view(self, request, extra_context=None):
        """Передать на страницу запуска сводку CRM-шапки, статус API и параметры формы."""
        from apps.core.sports import VenueSport

        continue_from_raw = (request.GET.get("continue_from") or "").strip()
        if "continue_from" in request.GET:
            mutable_get = request.GET.copy()
            mutable_get.pop("continue_from", None)
            request.GET = mutable_get

        ctx = dict(extra_context or {})
        nav = _build_discovery_nav_context()
        ctx["discovery_nav"] = nav
        ctx["twogis_configured"] = nav["twogis_configured"]
        ctx["yandex_configured"] = nav["yandex_configured"]
        ctx["any_search_configured"] = nav["any_search_configured"]
        ctx["gigachat_configured"] = nav["gigachat_configured"]
        ctx["gigachat_model"] = nav["gigachat_model"]
        ctx["provider_choices"] = CourtDiscoveryProvider.choices
        ctx["default_provider"] = nav["default_provider"]
        ctx["sport_choices"] = VenueSport.choices
        ctx["has_running_runs"] = bool(nav["running_runs"])
        ctx["discovery_page_size"] = DISCOVERY_PAGE_SIZE
        ctx["discovery_max_start_page"] = DISCOVERY_MAX_START_PAGE
        ctx["twogis_demo_max_page"] = TWOGIS_DEMO_MAX_PAGE

        launch_form: dict[str, Any] = {
            "city": "",
            "provider": nav["default_provider"],
            "venue_sport": VenueSport.TENNIS,
            "max_results": 30,
            "start_page": 1,
            "skip_existing": True,
            "use_llm": bool(nav["gigachat_configured"]),
            "continued_from": None,
        }
        if continue_from_raw.isdigit():
            source_run = CourtDiscoveryRun.objects.filter(
                pk=int(continue_from_raw)
            ).first()
            if source_run is not None:
                suggested_page = source_run.next_page or (
                    (source_run.last_page + 1)
                    if source_run.last_page > 0
                    else (source_run.start_page + 1)
                )
                suggested_page = max(
                    1, min(DISCOVERY_MAX_START_PAGE, int(suggested_page))
                )
                launch_form.update(
                    {
                        "city": source_run.city,
                        "provider": source_run.provider,
                        "venue_sport": source_run.venue_sport,
                        "max_results": source_run.max_results,
                        "start_page": suggested_page,
                        "skip_existing": True,
                        "use_llm": source_run.use_llm,
                        "continued_from": source_run,
                    }
                )
        ctx["launch_form"] = launch_form
        return super().changelist_view(request, extra_context=ctx)

    def get_changeform_initial_data(self, request):
        """Подставить активный источник поиска по умолчанию в стандартную форму добавления."""
        initial = super().get_changeform_initial_data(request)
        initial.setdefault("provider", get_default_discovery_provider())
        initial.setdefault("start_page", 1)
        initial.setdefault("skip_existing", True)
        return initial

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        """Передать контекст CRM-навигации на страницу просмотра запуска."""
        ctx = dict(extra_context or {})
        ctx["discovery_nav"] = _build_discovery_nav_context()
        return super().changeform_view(request, object_id, form_url, extra_context=ctx)

    def start_search_view(self, request):
        """Принять POST из формы быстрого запуска поиска по городу и стартовать в фоне."""
        if request.method != "POST":
            return HttpResponseRedirect(
                reverse("admin:courts_courtdiscoveryrun_changelist")
            )
        city = _normalize_city_from_catalog(request.POST.get("city") or "")
        raw_provider = (request.POST.get("provider") or "").strip()
        provider = (
            raw_provider
            if raw_provider in CourtDiscoveryProvider.values
            else get_default_discovery_provider()
        )
        venue_sport = (request.POST.get("venue_sport") or "tennis").strip()
        use_llm = request.POST.get("use_llm") in ("on", "1", "true", "True")
        skip_existing = request.POST.get("skip_existing") in ("on", "1", "true", "True")
        try:
            max_results = max(5, min(100, int(request.POST.get("max_results") or 30)))
        except ValueError:
            max_results = 30
        try:
            start_page = max(
                1,
                min(
                    DISCOVERY_MAX_START_PAGE,
                    int(request.POST.get("start_page") or 1),
                ),
            )
        except ValueError:
            start_page = 1

        if not city:
            messages.error(request, "Укажите город для автоматического поиска кортов.")
            return HttpResponseRedirect(
                reverse("admin:courts_courtdiscoveryrun_changelist")
            )

        run = CourtDiscoveryRun.objects.create(
            city=city[:120],
            provider=provider,
            venue_sport=venue_sport,
            max_results=max_results,
            start_page=start_page,
            skip_existing=skip_existing,
            use_llm=use_llm,
            status=CourtDiscoveryRunStatus.PENDING,
            started_by=request.user if request.user.is_authenticated else None,
        )
        start_discovery_run_async(run.pk)
        mode_bits = [f"со стр. {run.start_page}"]
        if run.skip_existing:
            mode_bits.append("пропуск существующих")
        messages.success(
            request,
            f"Автопоиск по городу «{run.city}» ({run.get_provider_display()}, "
            f"{', '.join(mode_bits)}) запущен в фоне (#{run.pk}). "
            "Страница будет обновлять прогресс автоматически; по завершении откройте список кандидатов.",
        )
        return HttpResponseRedirect(
            reverse("admin:courts_courtdiscoveryrun_changelist")
        )

    def save_model(self, request, obj, form, change):
        """Если запуск создан через стандартную форму «Добавить», сразу запустить его в фоне."""
        if not change and obj.city:
            obj.city = _normalize_city_from_catalog(obj.city)[:120]
        if not change and request.user.is_authenticated and not obj.started_by_id:
            obj.started_by = request.user
        super().save_model(request, obj, form, change)
        if not change:
            start_discovery_run_async(obj.pk)
            messages.success(
                request,
                f"Автопоиск по городу «{obj.city}» ({obj.get_provider_display()}) запущен в фоне (#{obj.pk}).",
            )

    @admin.display(description="Источник", ordering="provider")
    def provider_badge(self, obj: CourtDiscoveryRun) -> str:
        """Компактный бейдж источника поиска (2ГИС / Яндекс Поиск)."""
        labels = {
            CourtDiscoveryProvider.TWOGIS: ("cd-pill cd-pill--green", "2ГИС"),
            CourtDiscoveryProvider.YANDEX_SEARCH: (
                "cd-pill cd-pill--blue",
                "Яндекс Поиск",
            ),
        }
        css_cls, label = labels.get(
            obj.provider, ("cd-pill cd-pill--neutral", obj.get_provider_display())
        )
        return cast(str, format_html('<span class="{}">{}</span>', css_cls, label))

    @admin.display(description="Статус")
    def status_badge(self, obj: CourtDiscoveryRun) -> str:
        pill_classes = {
            CourtDiscoveryRunStatus.PENDING: "cd-pill cd-pill--neutral",
            CourtDiscoveryRunStatus.RUNNING: "cd-pill cd-pill--blue",
            CourtDiscoveryRunStatus.COMPLETED: "cd-pill cd-pill--green",
            CourtDiscoveryRunStatus.FAILED: "cd-pill cd-pill--red",
        }
        return cast(
            str,
            format_html(
                '<span class="{}">{}</span>',
                pill_classes.get(obj.status, "cd-pill cd-pill--neutral"),
                obj.get_status_display(),
            ),
        )

    @admin.display(description="Страницы / режим", ordering="start_page")
    def pagination_badge(self, obj: CourtDiscoveryRun) -> str:
        """Показать диапазон просмотренных страниц, режим пропуска и наличие продолжения."""
        from django.utils.safestring import mark_safe

        if obj.last_page and obj.last_page > obj.start_page:
            page_label = f"Стр. {obj.start_page}–{obj.last_page}"
        elif obj.last_page:
            page_label = f"Стр. {obj.last_page}"
        else:
            page_label = f"Со стр. {obj.start_page}"

        parts: list[str] = [
            format_html(
                '<span class="cd-pill cd-pill--neutral" title="{}">{}</span>',
                obj.pagination_note or "1 страница = 10 организаций",
                page_label,
            )
        ]
        if obj.skip_existing:
            parts.append(
                format_html(
                    '<span class="cd-pill cd-pill--blue" '
                    'title="Уже существующие на сайте корты и прошлые кандидаты пропускались при поиске">'
                    "{}</span>",
                    "Без дублей",
                )
            )
        if obj.has_more_pages and obj.next_page:
            parts.append(
                format_html(
                    '<span class="cd-muted-text" title="{}">→ стр. {}</span>',
                    obj.pagination_note
                    or f"В источнике остались организации — можно продолжить со стр. {obj.next_page}",
                    obj.next_page,
                )
            )
        return cast(
            str,
            mark_safe(f'<span class="cd-inline-stack">{"".join(parts)}</span>'),
        )

    @admin.display(description="Прогресс")
    def progress_display(self, obj: CourtDiscoveryRun) -> str:
        if not obj.total_found:
            return "—"
        return f"{obj.processed_count} / {obj.total_found}"

    @admin.display(description="Кандидаты и продолжение")
    def candidates_link(self, obj: CourtDiscoveryRun) -> str:
        from django.utils.safestring import mark_safe

        url = (
            reverse("admin:courts_courtdiscoverycandidate_changelist")
            + f"?run__id__exact={obj.pk}"
        )
        buttons: list[str] = [
            format_html(
                '<a href="{}" class="cd-btn cd-btn--sm">Открыть ({})</a>',
                url,
                obj.created_count,
            )
        ]
        if (
            obj.status == CourtDiscoveryRunStatus.COMPLETED
            and obj.has_more_pages
            and obj.next_page
        ):
            continue_url = (
                reverse("admin:courts_courtdiscoveryrun_changelist")
                + f"?continue_from={obj.pk}"
            )
            buttons.append(
                format_html(
                    '<a href="{url}" class="cd-btn cd-btn--sm cd-btn--primary" '
                    'data-cd-prefill-run="1" '
                    'data-run-id="{run_id}" '
                    'data-city="{city}" '
                    'data-provider="{provider}" '
                    'data-sport="{sport}" '
                    'data-limit="{limit}" '
                    'data-start-page="{next_page}" '
                    'data-use-llm="{use_llm}" '
                    'title="Заполнить форму запуска выше, чтобы продолжить этот поиск со стр. {next_page}">'
                    "Со стр. {next_page} →</a>",
                    url=continue_url,
                    run_id=obj.pk,
                    city=obj.city,
                    provider=obj.provider,
                    sport=obj.venue_sport,
                    limit=obj.max_results,
                    next_page=obj.next_page,
                    use_llm="1" if obj.use_llm else "0",
                )
            )
        return cast(
            str,
            mark_safe(f'<span class="cd-inline-stack">{"".join(buttons)}</span>'),
        )


@admin.register(CourtDiscoveryCandidate)
class CourtDiscoveryCandidateAdmin(admin.ModelAdmin):
    """Просмотр, доработка и массовое добавление найденных автопоиском кортов."""

    form = CourtDiscoveryCandidateAdminForm
    change_list_template = "admin/courts/courtdiscoverycandidate/change_list.html"
    change_form_template = "admin/courts/courtdiscoverycandidate/change_form.html"

    class Media:
        js = ("js/city_autocomplete.js", "js/admin_court_surfaces.js")
        css = {"all": ("css/admin_court_surfaces.css",)}

    def changelist_view(self, request, extra_context=None):
        """Передать сводку CRM-шапки и текущий фильтр статуса на список кандидатов."""
        ctx = dict(extra_context or {})
        ctx["discovery_nav"] = _build_discovery_nav_context()
        ctx["current_status_filter"] = (request.GET.get("status__exact") or "").strip()
        return super().changelist_view(request, extra_context=ctx)

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        """Передать сводку CRM-шапки на карточку редактирования кандидата."""
        ctx = dict(extra_context or {})
        ctx["discovery_nav"] = _build_discovery_nav_context()
        return super().changeform_view(request, object_id, form_url, extra_context=ctx)

    list_display = (
        "name",
        "city",
        "address",
        "status_badge",
        "completeness_badge",
        "missing_summary",
        "schedule_badge",
        "photos_count_display",
        "duplicate_link",
        "imported_link",
    )
    list_filter = (
        "status",
        "external_source",
        "run",
        "city",
        "venue_sport",
        "llm_used",
    )
    search_fields = ("name", "city", "address", "website", "phone")
    raw_id_fields = ("duplicate_of", "imported_court", "run")
    readonly_fields = (
        "run",
        "external_source",
        "external_id",
        "llm_used",
        "completeness_report",
        "photo_selector_widget",
        "schedule_sources_preview",
        "duplicate_of",
        "imported_court",
        "created_at",
        "updated_at",
    )
    actions = [
        "import_selected_candidates",
        "redetect_schedule_sources_for_selected_candidates",
        "mark_selected_rejected",
    ]

    fieldsets = (
        (
            "Сводка проверки",
            {
                "fields": (
                    "run",
                    "external_source",
                    "status",
                    "llm_used",
                    "duplicate_of",
                    "imported_court",
                    "completeness_report",
                )
            },
        ),
        (
            "Основная информация",
            {
                "fields": (
                    "name",
                    "city",
                    "address",
                    "district",
                    "region",
                    "geo_area",
                    "description",
                )
            },
        ),
        (
            "Характеристики",
            {
                "fields": (
                    "venue_sport",
                    "courts_count",
                    "has_lighting",
                    "is_indoor",
                    "indoor_surfaces",
                    "is_outdoor",
                    "outdoor_surfaces",
                    "has_glass_walls",
                    "padel_surfaces",
                )
            },
        ),
        (
            "Особенности",
            {
                "fields": (
                    "sells_balls",
                    "sells_water",
                    "multiple_payment_methods",
                    "racket_rental",
                    "has_parking",
                    "racket_stringing",
                    "has_training",
                )
            },
        ),
        (
            "Контакты и цены",
            {
                "fields": (
                    "phone",
                    "working_hours",
                    "whatsapp",
                    "website",
                    "latitude",
                    "longitude",
                    "price_per_hour",
                    "rental_price_min",
                    "rental_price_max",
                )
            },
        ),
        (
            "Найденные фото (выбор перед добавлением)",
            {
                "fields": ("photo_selector_widget",),
            },
        ),
        (
            "Найденное онлайн-расписание",
            {
                "fields": ("schedule_sources_preview",),
            },
        ),
    )

    def save_model(self, request, obj: CourtDiscoveryCandidate, form, change) -> None:
        """Сохранить выбор фото из чекбоксов и пересчитать полноту карточки."""
        if change and request.POST.get("_photo_selector_present") == "1":
            selected_urls = set(request.POST.getlist("selected_photo_urls"))
            main_url = (request.POST.get("main_photo_url") or "").strip()
            updated_photos: list[dict] = []
            for item in obj.photo_candidates or []:
                if not isinstance(item, dict) or not item.get("url"):
                    continue
                url = str(item["url"])
                updated_photos.append(
                    {
                        **item,
                        "selected": url in selected_urls,
                        "is_main": url == main_url,
                    }
                )
            obj.photo_candidates = updated_photos

        obj.refresh_review_state()
        super().save_model(request, obj, form, change)

    @admin.display(description="Статус")
    def status_badge(self, obj: CourtDiscoveryCandidate) -> str:
        pill_classes = {
            CourtDiscoveryCandidateStatus.READY: "cd-pill cd-pill--green",
            CourtDiscoveryCandidateStatus.NEEDS_REVIEW: "cd-pill cd-pill--amber",
            CourtDiscoveryCandidateStatus.DUPLICATE: "cd-pill cd-pill--purple",
            CourtDiscoveryCandidateStatus.IMPORTED: "cd-pill cd-pill--blue",
            CourtDiscoveryCandidateStatus.REJECTED: "cd-pill cd-pill--neutral",
        }
        return cast(
            str,
            format_html(
                '<span class="{}">{}</span>',
                pill_classes.get(obj.status, "cd-pill cd-pill--neutral"),
                obj.get_status_display(),
            ),
        )

    @admin.display(description="Полнота")
    def completeness_badge(self, obj: CourtDiscoveryCandidate) -> str:
        filled, total, _, _ = obj.compute_completeness()
        pill_cls = (
            "cd-pill cd-pill--green"
            if filled >= 8
            else ("cd-pill cd-pill--amber" if filled >= 5 else "cd-pill cd-pill--red")
        )
        return cast(
            str,
            format_html(
                '<span class="{}">{}/{}</span>',
                pill_cls,
                filled,
                total,
            ),
        )

    @admin.display(description="Что проверить / не найдено")
    def missing_summary(self, obj: CourtDiscoveryCandidate) -> str:
        missing = list(obj.missing_fields or [])
        if not missing:
            return cast(
                str,
                format_html(
                    '<span class="{}">{}</span>',
                    "cd-pill cd-pill--green",
                    "Всё заполнено",
                ),
            )
        preview = ", ".join(missing[:4])
        if len(missing) > 4:
            preview += f" (+{len(missing) - 4})"
        return cast(
            str, format_html('<span class="cd-missing-text">{}</span>', preview)
        )

    @admin.display(description="Расписание")
    def schedule_badge(self, obj: CourtDiscoveryCandidate) -> str:
        supported = obj.supported_schedule_sources()
        if not supported:
            return cast(
                str,
                format_html('<span class="{}">{}</span>', "cd-muted-text", "Нет"),
            )
        providers = sorted({str(s.get("provider", "")).upper() for s in supported})
        label = ", ".join(providers)
        if len(supported) > 1:
            label += f" ({len(supported)})"
        return cast(
            str,
            format_html('<span class="cd-pill cd-pill--green">{}</span>', label),
        )

    @admin.display(description="Фото")
    def photos_count_display(self, obj: CourtDiscoveryCandidate) -> str:
        selected = len(obj.selected_photo_urls())
        total = len(obj.photo_candidates or [])
        if not total:
            return "0"
        return f"{selected}/{total}"

    @admin.display(description="Дубль")
    def duplicate_link(self, obj: CourtDiscoveryCandidate) -> str:
        if not obj.duplicate_of_id:
            return "—"
        url = reverse("admin:courts_court_change", args=[obj.duplicate_of_id])
        return cast(
            str,
            format_html(
                '<a href="{}" target="_blank">{}</a>', url, obj.duplicate_of.name
            ),
        )

    @admin.display(description="Корт на сайте")
    def imported_link(self, obj: CourtDiscoveryCandidate) -> str:
        if not obj.imported_court_id:
            return "—"
        url = reverse("admin:courts_court_change", args=[obj.imported_court_id])
        return cast(
            str,
            format_html(
                '<a href="{}" target="_blank">{}</a>', url, obj.imported_court.name
            ),
        )

    @admin.display(description="Отчёт по данным")
    def completeness_report(self, obj: CourtDiscoveryCandidate) -> str:
        from django.utils.safestring import mark_safe

        filled, total, missing, notes = obj.compute_completeness()
        all_notes = list(dict.fromkeys([*(obj.review_notes or []), *notes]))
        parts: list[str] = [
            format_html(
                "<div><strong>Заполнено: {} из {}</strong></div>", filled, total
            )
        ]
        if missing:
            parts.append(
                format_html(
                    "<div style='margin-top:6px;'><strong>Не найдено:</strong> {}</div>",
                    ", ".join(missing),
                )
            )
        if all_notes:
            items = "".join(format_html("<li>{}</li>", n) for n in all_notes)
            parts.append(
                format_html(
                    "<div style='margin-top:6px;'><strong>Рекомендации:</strong>"
                    "<ul style='margin:4px 0 0 18px;'>{}</ul></div>",
                    mark_safe(items),
                )
            )
        return cast(str, mark_safe("".join(parts)))

    @admin.display(description="Выберите фото для загрузки")
    def photo_selector_widget(self, obj: CourtDiscoveryCandidate) -> str:
        photos = [
            p
            for p in (obj.photo_candidates or [])
            if isinstance(p, dict) and p.get("url")
        ]
        if not photos:
            return "Фотографии на сайте клуба не найдены."

        cards: list[str] = [
            '<input type="hidden" name="_photo_selector_present" value="1">',
            '<div class="cd-photo-grid">',
        ]
        for idx, item in enumerate(photos):
            url = str(item["url"])
            checked = "checked" if item.get("selected", True) else ""
            is_main = (
                "checked"
                if item.get("is_main")
                or (idx == 0 and not any(p.get("is_main") for p in photos))
                else ""
            )
            cards.append(
                format_html(
                    '<div class="cd-photo-card">'
                    '<a href="{url}" target="_blank" rel="noopener noreferrer">'
                    '<img src="{url}" alt="">'
                    "</a>"
                    "<label>"
                    '<input type="checkbox" name="selected_photo_urls" value="{url}" {checked}> Загрузить</label>'
                    "<label>"
                    '<input type="radio" name="main_photo_url" value="{url}" {is_main}> Главное фото</label>'
                    "</div>",
                    url=url,
                    checked=checked,
                    is_main=is_main,
                )
            )
        cards.append("</div>")
        from django.utils.safestring import mark_safe

        return cast(str, mark_safe("".join(cards)))

    @admin.display(description="Найденные виджеты расписания")
    def schedule_sources_preview(self, obj: CourtDiscoveryCandidate) -> str:
        sources = obj.detected_schedule_sources or []
        if not sources:
            return "Виджеты онлайн-расписания на сайте не найдены."
        rows: list[str] = ["<ul style='margin:0;padding-left:18px;'>"]
        for item in sources:
            if not isinstance(item, dict):
                continue
            status_txt = (
                "поддерживается ✓" if item.get("supported") else "не поддерживается"
            )
            rows.append(
                format_html(
                    "<li><strong>{}</strong> [<code>{}</code>] — {} ({})</li>",
                    item.get("provider", ""),
                    item.get("external_id", ""),
                    status_txt,
                    item.get("note", ""),
                )
            )
        rows.append("</ul>")
        from django.utils.safestring import mark_safe

        return cast(str, mark_safe("".join(rows)))

    @admin.action(description="Добавить выбранные корты на сайт (с фото и расписанием)")
    def import_selected_candidates(self, request, queryset) -> None:
        """Создать Court, скачать выбранные фото и подключить/синхронизировать расписание."""
        skipped_duplicates = queryset.filter(
            status=CourtDiscoveryCandidateStatus.DUPLICATE
        ).count()
        eligible = queryset.exclude(
            status__in=[
                CourtDiscoveryCandidateStatus.IMPORTED,
                CourtDiscoveryCandidateStatus.REJECTED,
                CourtDiscoveryCandidateStatus.DUPLICATE,
            ]
        )
        imported = 0
        total_photos = 0
        total_slots = 0
        errors = 0

        for candidate in eligible:
            try:
                _, photos_saved, slots_synced = import_candidate_to_court(
                    candidate,
                    download_photos=True,
                    sync_schedule=True,
                )
                imported += 1
                total_photos += photos_saved
                total_slots += slots_synced
            except Exception as exc:
                logger.exception("Ошибка импорта кандидата #%s: %s", candidate.pk, exc)
                errors += 1

        if imported:
            messages.success(
                request,
                f"Добавлено кортов на сайт: {imported} "
                f"(загружено фото: {total_photos}, синхронизировано слотов расписания: {total_slots}).",
            )
        if skipped_duplicates:
            messages.warning(
                request,
                f"Пропущено дублей: {skipped_duplicates} — они уже совпадают с кортами на сайте. "
                "Если нужно импортировать такой объект вручную, откройте его карточку и смените статус.",
            )
        if errors:
            messages.error(
                request,
                f"Не удалось добавить кандидатов: {errors}. Подробности в логе.",
            )
        if not imported and not errors and not skipped_duplicates:
            messages.info(
                request,
                "Среди выбранных нет новых кандидатов (уже добавленные, дубли и отклонённые пропускаются).",
            )

    @admin.action(
        description="Перепроверить виджеты расписания на сайтах выбранных кандидатов"
    )
    def redetect_schedule_sources_for_selected_candidates(
        self, request, queryset
    ) -> None:
        """Заново просканировать сайты выбранных кандидатов для поиска виджетов расписания."""
        checked = 0
        with_supported = 0
        for candidate in queryset:
            website = (candidate.website or "").strip()
            if not website:
                continue
            checked += 1
            detected = detect_schedule_sources_for_url(website)
            candidate.detected_schedule_sources = [
                {
                    "provider": item.provider,
                    "external_id": item.external_id,
                    "booking_url": item.booking_url,
                    "config": item.config,
                    "supported": item.supported,
                    "note": item.note,
                }
                for item in detected
            ]
            candidate.save(update_fields=["detected_schedule_sources", "updated_at"])
            if any(item.supported for item in detected):
                with_supported += 1

        if checked == 0:
            messages.info(
                request,
                "У выбранных кандидатов не указан сайт — проверять нечего.",
            )
            return
        messages.success(
            request,
            f"Перепроверено сайтов кандидатов: {checked}. "
            f"Поддерживаемые виджеты найдены у: {with_supported}.",
        )

    @admin.action(description="Отклонить выбранных кандидатов")
    def mark_selected_rejected(self, request, queryset) -> None:
        updated = queryset.exclude(
            status=CourtDiscoveryCandidateStatus.IMPORTED
        ).update(status=CourtDiscoveryCandidateStatus.REJECTED)
        messages.success(request, f"Отклонено кандидатов: {updated}.")
