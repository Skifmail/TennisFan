"""URL-маршруты аналитики: экран в панели и приёмники событий."""

from django.urls import path

from apps.analytics import views

urlpatterns = [
    path(
        "platform/analytics/",
        views.analytics_dashboard,
        name="platform_analytics",
    ),
    path(
        "api/analytics/presence/",
        views.analytics_presence,
        name="analytics_presence",
    ),
    path(
        "api/analytics/event/",
        views.analytics_event,
        name="analytics_event",
    ),
]
