from django.urls import path

from . import views

urlpatterns = [
    path(
        "social-personal-data/",
        views.legal_document,
        {"slug": "social-personal-data"},
        name="legal_social_personal_data",
    ),
    path(
        "chat-rules/",
        views.legal_document,
        {"slug": "chat-rules"},
        name="legal_chat_rules",
    ),
    path(
        "chat-personal-data/",
        views.legal_document,
        {"slug": "chat-personal-data"},
        name="legal_chat_personal_data",
    ),
    path(
        "chat-disclosure/",
        views.legal_document,
        {"slug": "chat-disclosure"},
        name="legal_chat_disclosure",
    ),
    path("", views.legal_index, name="legal_index"),
    path(
        "personal-data/",
        views.legal_document,
        {"slug": "personal-data"},
        name="legal_personal_data",
    ),
    path("privacy/", views.legal_document, {"slug": "privacy"}, name="legal_privacy"),
    path("offer/", views.legal_document, {"slug": "offer"}, name="legal_offer"),
    path("terms/", views.legal_document, {"slug": "terms"}, name="legal_terms"),
    path(
        "fan-token/",
        views.legal_document,
        {"slug": "fan-token"},
        name="legal_fan_token",
    ),
    path(
        "club-organizer-rules/",
        views.legal_document,
        {"slug": "club-organizer-rules"},
        name="legal_club_organizer_rules",
    ),
    path(
        "sparring-rules/",
        views.legal_document,
        {"slug": "sparring-rules"},
        name="legal_sparring_rules",
    ),
]

urlpatterns += [
    path(
        f"{slug}/",
        views.legal_document,
        {"slug": slug},
        name="legal_" + slug.replace("-", "_"),
    )
    for slug in views.JUNIOR_DOCS
]
