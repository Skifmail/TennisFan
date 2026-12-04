"""URL-адреса личного кабинета игрока: /my/..."""

from django.urls import path

from . import my_applications

urlpatterns = [
    path(
        "applications/",
        my_applications.my_applications,
        name="my_applications",
    ),
    path(
        "applications/tournaments/<slug:slug>/cancel/",
        my_applications.my_application_cancel_tournament,
        name="my_application_cancel_tournament",
    ),
    path(
        "applications/tournaments/<slug:slug>/withdraw/",
        my_applications.my_application_withdraw_tournament,
        name="my_application_withdraw_tournament",
    ),
]
