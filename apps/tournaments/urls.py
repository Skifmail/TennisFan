"""
Tournaments app URLs.
"""

from django.urls import path, re_path

from apps.core.geo import REGION_SLUGS

from . import manual_stage_views, views
from .landing import VARIANT_SLUGS

# Регион и формат — закрытые перечисления, поэтому попадают в регулярное
# выражение: иначе `/tournaments/moscow/` перехватил бы маршрут детальной
# страницы турнира, где slug тоже стоит первым сегментом.
_REGION = "|".join(REGION_SLUGS)
_VARIANT = "|".join(VARIANT_SLUGS)

urlpatterns = [
    path(
        "<slug:slug>/manage/stages/",
        manual_stage_views.manage_stages,
        name="tournament_manage_stages",
    ),
    path(
        "<slug:slug>/manage/onsite-payment/<int:payment_id>/confirm/",
        views.tournament_manage_confirm_onsite_payment,
        name="tournament_manage_confirm_onsite_payment",
    ),
    path(
        "<slug:slug>/manage/postpayment/<int:invoice_id>/receive/",
        views.tournament_manage_receive_postpayment,
        name="tournament_manage_receive_postpayment",
    ),
    path("", views.tournament_list, name="tournament_list"),
    path("archive/", views.tournament_archive, name="tournament_archive"),
    path("map/", views.tournament_map, name="tournament_map"),
    re_path(
        rf"^(?P<region_slug>{_REGION})/$",
        views.tournament_region_landing,
        name="tournament_region_landing",
    ),
    re_path(
        rf"^(?P<region_slug>{_REGION})/(?P<variant_slug>{_VARIANT})/$",
        views.tournament_region_landing,
        name="tournament_region_variant_landing",
    ),
    re_path(
        rf"^(?P<region_slug>{_REGION})/(?P<area_slug>[-\w]+)/$",
        views.tournament_region_landing,
        name="tournament_area_landing",
    ),
    re_path(
        rf"^(?P<region_slug>{_REGION})/(?P<area_slug>[-\w]+)/"
        rf"(?P<variant_slug>{_VARIANT})/$",
        views.tournament_region_landing,
        name="tournament_area_variant_landing",
    ),
    path("tables/", views.tournament_tables_list, name="tournament_tables_list"),
    path(
        "tables/<slug:slug>/",
        views.tournament_tables_detail,
        name="tournament_tables_detail",
    ),
    path("champions-league/", views.champions_league, name="champions_league"),
    path("my/", views.my_matches, name="my_matches"),
    path("my/sparring/", views.my_sparring_matches, name="my_sparring_matches"),
    path(
        "match/<int:pk>/extend-deadline/",
        views.extend_sparring_match_deadline,
        name="extend_sparring_match_deadline",
    ),
    path("match/<int:pk>/propose/", views.propose_result, name="propose_result"),
    path("proposal/<int:pk>/confirm/", views.confirm_proposal, name="confirm_proposal"),
    path(
        "<slug:slug>/register/", views.tournament_register, name="tournament_register"
    ),
    path(
        "<slug:slug>/register/required/",
        views.tournament_register_required,
        name="tournament_register_required",
    ),
    path(
        "<slug:slug>/register/doubles/",
        views.tournament_register_doubles,
        name="tournament_register_doubles",
    ),
    path(
        "<slug:slug>/join-team/<int:team_id>/",
        views.tournament_join_team,
        name="tournament_join_team",
    ),
    path(
        "<slug:slug>/postpayment/onsite/",
        views.tournament_postpayment_onsite,
        name="tournament_postpayment_onsite",
    ),
    path(
        "<slug:slug>/manage/",
        views.tournament_manage,
        name="tournament_manage",
    ),
    path(
        "<slug:slug>/manage/export/regulation/",
        views.tournament_export_regulation,
        name="tournament_export_regulation",
    ),
    path(
        "<slug:slug>/manage/export/bracket/",
        views.tournament_export_bracket,
        name="tournament_export_bracket",
    ),
    path(
        "<slug:slug>/manage/generate-bracket/",
        views.tournament_manage_generate_bracket,
        name="tournament_manage_generate_bracket",
    ),
    path(
        "<slug:slug>/manage/pairs/",
        views.tournament_manage_pairs,
        name="tournament_manage_pairs",
    ),
    path(
        "<slug:slug>/manage/pairs/start/",
        views.tournament_manage_pairs_start,
        name="tournament_manage_pairs_start",
    ),
    path(
        "<slug:slug>/manage/pairs/save/",
        views.tournament_manage_pairs_save,
        name="tournament_manage_pairs_save",
    ),
    path(
        "<slug:slug>/manage/pairs/settings/",
        views.tournament_manage_pairs_settings,
        name="tournament_manage_pairs_settings",
    ),
    path(
        "<slug:slug>/manage/pairs/match/<int:pk>/update/",
        views.tournament_manage_pair_update,
        name="tournament_manage_pair_update",
    ),
    path(
        "<slug:slug>/manage/retroactive/enable/",
        views.tournament_manage_enable_retroactive,
        name="tournament_manage_enable_retroactive",
    ),
    path(
        "<slug:slug>/manage/retroactive/payment/",
        views.tournament_manage_set_retroactive_payment,
        name="tournament_manage_set_retroactive_payment",
    ),
    path(
        "<slug:slug>/manage/cancel/",
        views.tournament_manage_cancel,
        name="tournament_manage_cancel",
    ),
    path(
        "<slug:slug>/manage/extend-registration/",
        views.tournament_manage_extend_registration,
        name="tournament_manage_extend_registration",
    ),
    path(
        "<slug:slug>/manage/reopen/",
        views.tournament_manage_reopen,
        name="tournament_manage_reopen",
    ),
    path(
        "<slug:slug>/manage/compose-pair/",
        views.tournament_manage_compose_pair,
        name="tournament_manage_compose_pair",
    ),
    path(
        "<slug:slug>/manage/generate-groups/",
        views.tournament_manage_generate_groups,
        name="tournament_manage_generate_groups",
    ),
    path(
        "<slug:slug>/manage/generate-playoffs/",
        views.tournament_manage_generate_playoffs,
        name="tournament_manage_generate_playoffs",
    ),
    path(
        "<slug:slug>/manage/intermediate-results/",
        views.tournament_manage_intermediate_results,
        name="tournament_manage_intermediate_results",
    ),
    path(
        "<slug:slug>/manage/intermediate-results/generate-main/",
        views.tournament_manage_intermediate_generate_main,
        name="tournament_manage_intermediate_generate_main",
    ),
    path(
        "<slug:slug>/manage/intermediate-results/generate-consolation/",
        views.tournament_manage_intermediate_generate_consolation,
        name="tournament_manage_intermediate_generate_consolation",
    ),
    path(
        "<slug:slug>/manage/finalize/",
        views.tournament_manage_finalize,
        name="tournament_manage_finalize",
    ),
    path(
        "<slug:slug>/manage/match/<int:pk>/result/",
        views.tournament_manage_match_result,
        name="tournament_manage_match_result",
    ),
    path(
        "<slug:slug>/manage/match/<int:pk>/deadline/",
        views.tournament_manage_match_deadline,
        name="tournament_manage_match_deadline",
    ),
    path(
        "<slug:slug>/manage/match/<int:pk>/walkover/",
        views.tournament_manage_match_walkover,
        name="tournament_manage_match_walkover",
    ),
    path(
        "<slug:slug>/manage/search-participants/",
        views.tournament_manage_search_participants,
        name="tournament_manage_search_participants",
    ),
    path(
        "<slug:slug>/manage/add-participant/",
        views.tournament_manage_add_participant,
        name="tournament_manage_add_participant",
    ),
    path(
        "<slug:slug>/manage/add-participant/<int:player_id>/confirm/",
        views.tournament_manage_add_participant_confirm,
        name="tournament_manage_add_participant_confirm",
    ),
    path(
        "<slug:slug>/manage/add-participant/force/",
        views.tournament_manage_add_participant_force,
        name="tournament_manage_add_participant_force",
    ),
    path(
        "<slug:slug>/manage/add-participant/send-payment-notification/",
        views.tournament_manage_send_payment_notification,
        name="tournament_manage_send_payment_notification",
    ),
    path(
        "<slug:slug>/manage/remove-participant/",
        views.tournament_manage_remove_participant,
        name="tournament_manage_remove_participant",
    ),
    path(
        "<slug:slug>/manage/withdraw-participant/",
        views.tournament_manage_withdraw_participant,
        name="tournament_manage_withdraw_participant",
    ),
    path(
        "<slug:slug>/photos/upload/",
        views.tournament_photo_upload,
        name="tournament_photo_upload",
    ),
    path(
        "<slug:slug>/photos/prompt-dismiss/",
        views.tournament_photo_prompt_dismiss,
        name="tournament_photo_prompt_dismiss",
    ),
    path(
        "<slug:slug>/photos/<int:pk>/delete/",
        views.tournament_photo_delete,
        name="tournament_photo_delete",
    ),
    path(
        "<slug:slug>/photos/<int:pk>/toggle-winner/",
        views.tournament_photo_toggle_winner,
        name="tournament_photo_toggle_winner",
    ),
    path("<slug:slug>/", views.tournament_detail, name="tournament_detail"),
    path("match/<int:pk>/", views.match_detail, name="match_detail"),
]
