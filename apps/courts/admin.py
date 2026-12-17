"""
Courts admin configuration.
"""

import logging
from typing import cast

from django.conf import settings
from django.contrib import admin, messages
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html

from .forms import CourtAdminForm, CourtApplicationAdminForm
from .geocoder import _normalize_address_for_geocode, geocode_address
from .models import (
    Court,
    CourtApplication,
    CourtApplicationStatus,
    CourtAvailabilitySlot,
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
        js = ("js/admin_court_surfaces.js",)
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
    """Управление источниками онлайн-расписания кортов (FindSport, VivaCRM, YCLIENTS, Reservi)."""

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
