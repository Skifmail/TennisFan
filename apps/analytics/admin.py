"""Админка аналитики: только просмотр сырых данных для разбора инцидентов."""

from __future__ import annotations

from django.contrib import admin
from django.db.models import QuerySet
from django.http import HttpRequest

from apps.analytics.models import AnalyticsEvent, DailyStat, PageView, Presence


class ReadOnlyAnalyticsAdmin(admin.ModelAdmin):
    """Базовая read-only админка для таблиц аналитики."""

    list_per_page = 50
    show_full_result_count = False

    def has_add_permission(self, request: HttpRequest) -> bool:
        """Запретить ручное создание записей аналитики.

        Args:
            request: Текущий запрос админки.

        Returns:
            bool: Всегда False.
        """
        return False

    def has_change_permission(
        self, request: HttpRequest, obj: object | None = None
    ) -> bool:
        """Запретить редактирование записей аналитики.

        Args:
            request: Текущий запрос админки.
            obj: Редактируемый объект.

        Returns:
            bool: Всегда False.
        """
        return False


@admin.register(PageView)
class PageViewAdmin(ReadOnlyAnalyticsAdmin):
    """Журнал просмотров страниц."""

    list_display = (
        "created_at",
        "visitor_key",
        "user",
        "path",
        "device",
        "referer_host",
        "is_staff",
    )
    list_filter = ("device", "is_staff")
    date_hierarchy = "created_at"
    search_fields = ("path", "visitor_key")
    fields = (
        "created_at",
        "visitor_key",
        "user",
        "is_staff",
        "path",
        "view_name",
        "referer_host",
        "device",
        "ip_hash",
    )

    def get_queryset(self, request: HttpRequest) -> QuerySet[PageView]:
        """Подгрузить пользователей одним запросом.

        Args:
            request: Текущий запрос админки.

        Returns:
            QuerySet[PageView]: Просмотры с select_related пользователя.
        """
        return super().get_queryset(request).select_related("user")


@admin.register(Presence)
class PresenceAdmin(ReadOnlyAnalyticsAdmin):
    """Визиты посетителей за двое суток."""

    list_display = (
        "visitor_key",
        "user",
        "current_path",
        "current_title",
        "device",
        "first_seen",
        "last_seen",
        "pageviews",
    )
    list_filter = ("day", "device", "is_staff")
    search_fields = ("visitor_key", "current_path", "current_title")
    fields = (
        "visitor_key",
        "user",
        "is_staff",
        "day",
        "number",
        "first_seen",
        "last_seen",
        "current_path",
        "current_title",
        "device",
        "pageviews",
    )

    def get_queryset(self, request: HttpRequest) -> QuerySet[Presence]:
        """Подгрузить пользователей одним запросом.

        Args:
            request: Текущий запрос админки.

        Returns:
            QuerySet[Presence]: Сессии с select_related пользователя.
        """
        return super().get_queryset(request).select_related("user")


@admin.register(AnalyticsEvent)
class AnalyticsEventAdmin(ReadOnlyAnalyticsAdmin):
    """Пользовательские события (клики и действия интерфейса)."""

    list_display = ("created_at", "name", "path", "visitor_key", "user")
    list_filter = ("name",)
    date_hierarchy = "created_at"
    search_fields = ("name", "path", "visitor_key")

    def get_queryset(self, request: HttpRequest) -> QuerySet[AnalyticsEvent]:
        """Подгрузить пользователей одним запросом.

        Args:
            request: Текущий запрос админки.

        Returns:
            QuerySet[AnalyticsEvent]: События с select_related пользователя.
        """
        return super().get_queryset(request).select_related("user")


@admin.register(DailyStat)
class DailyStatAdmin(ReadOnlyAnalyticsAdmin):
    """Дневные агрегаты посещаемости."""

    list_display = (
        "date",
        "pageviews",
        "visitors",
        "registered_visitors",
        "guest_visitors",
        "new_users",
        "events",
        "visits",
        "avg_duration_sec",
    )
    date_hierarchy = "date"
