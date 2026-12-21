"""Турниры своего города, остальные по расстоянию и переход с главной."""

from datetime import date, timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.core.home_city_counters import build_home_city_counters
from apps.core.models import City
from apps.core.sports import Sport
from apps.tournaments.models import (
    Tournament,
    TournamentStatus,
    TournamentTeam,
    TournamentVariant,
    TournamentWithdrawal,
)
from apps.users.models import Player
from tests.support.factories import make_player, make_tournament

pytestmark = pytest.mark.django_db


@pytest.fixture
def tournament_viewer(client: Client) -> Player:
    """Создаёт игрока с известными координатами города.

    Args:
        client: Клиент Django.

    Returns:
        Авторизованный игрок.
    """
    for name, lat, lng in [
        ("Старт", 55.5, 38.2),
        ("Ближе", 55.6, 38.3),
        ("Дальше", 43.5, 39.7),
    ]:
        City.objects.create(name=name, lat=lat, lng=lng)
    player = make_player(email_suffix="tournament-feed")
    Player.objects.filter(pk=player.pk).update(city="Старт")
    player.refresh_from_db()
    client.force_login(player.user)
    return player


def _event(slug: str, city: str, *, status: str = "active") -> Tournament:
    return make_tournament(name=slug, slug=slug, city=city, status=status)


def test_tournaments_when_entering_should_rank_own_near_far_unknown_and_group(
    client: Client,
    tournament_viewer: Player,
) -> None:
    """Близость определяется по городу игрока, а не по времени создания."""
    unknown = _event("unknown-event", "Без координат")
    far = _event("far-event", "Дальше")
    local = _event("local-event", "Старт")
    near = _event("near-event", "Ближе")
    response = client.get(reverse("tournament_list"), secure=True)
    assert response.context["tournaments"] == [local, near, far, unknown]
    html = response.content.decode()
    assert html.index("Рядом с вами") < html.index("local-event")
    assert (
        html.index("local-event")
        < html.index("В других городах")
        < html.index("near-event")
    )
    assert (
        response.context["tournaments"][1].distance_km
        < response.context["tournaments"][2].distance_km
    )


def test_tournaments_when_any_listed_city_matches_viewer_should_be_local(
    client: Client,
    tournament_viewer: Player,
) -> None:
    """Турнир с несколькими городами попадает в «Рядом с вами» при совпадении любого."""
    multi = _event("multi-city-event", "Дальше, Старт, Ближе")
    response = client.get(reverse("tournament_list"), secure=True)

    assert response.context["tournaments"] == [multi]
    card = response.context["tournaments"][0]
    assert card.is_local is True
    assert card.distance_km == 0.0
    html = response.content.decode()
    assert html.index("Рядом с вами") < html.index("multi-city-event")
    assert "В других городах" not in html


def test_tournaments_when_city_manually_selected_should_not_expand_scope(
    client: Client,
    tournament_viewer: Player,
) -> None:
    """Ручной фильтр продолжает ограничивать выдачу, остальные не добавляются."""
    _event("local-event", "Старт")
    selected = _event("far-event", "Дальше")
    response = client.get(reverse("tournament_list"), {"city": "Дальше"}, secure=True)
    assert response.context["tournaments"] == [selected]


def test_tournaments_when_second_page_crosses_city_boundary_should_keep_sections(
    client: Client,
    tournament_viewer: Player,
) -> None:
    """Группы корректны на границе существующей пагинации по 20 турниров."""
    for index in range(21):
        _event(f"local-{index}", "Старт")
    _event("near-event", "Ближе")
    response = client.get(reverse("tournament_list"), {"page": 2}, secure=True)
    assert len(response.context["tournaments"]) == 2
    assert [row.city for row in response.context["tournaments"]] == ["Старт", "Ближе"]
    assert "Рядом с вами" in response.content.decode()
    assert "В других городах" in response.content.decode()


def test_tournaments_when_guest_or_archive_should_preserve_existing_status_order(
    client: Client,
    tournament_viewer: Player,
) -> None:
    """Гости сохраняют сортировку статусов, архив — даты завершения."""
    _event("local-done", "Старт", status=str(TournamentStatus.COMPLETED))
    active = _event("far-active", "Дальше")
    client.logout()
    response = client.get(reverse("tournament_list"), secure=True)
    assert response.context["tournaments"][0] == active
    assert "Рядом с вами" not in response.content.decode()
    client.force_login(tournament_viewer.user)
    recent = _event("far-done", "Дальше", status=str(TournamentStatus.COMPLETED))
    Tournament.objects.filter(pk=recent.pk).update(
        end_date=date.today() + timedelta(days=1)
    )
    archive = client.get(reverse("tournament_archive"), secure=True)
    assert archive.context["tournaments"][0].pk == recent.pk
    assert "Рядом с вами" not in archive.content.decode()


def test_home_when_tournament_counter_clicked_should_open_unrestricted_feed() -> None:
    """Ссылка с главной не запирает игрока в одном городе и добавляет ?new=1 при новых."""
    empty_counters = build_home_city_counters(
        city="Старт", tournaments_seen_at=None, sparrings_seen_at=None
    )
    assert empty_counters.tournaments.url == reverse("tournament_list")

    _event("fresh-local", "Старт")
    new_counters = build_home_city_counters(
        city="Старт", tournaments_seen_at=None, sparrings_seen_at=None
    )
    assert new_counters.tournaments.url == f"{reverse('tournament_list')}?new=1"


def test_tournaments_new_filter_shows_only_last_seven_days_in_proximity_order(
    client: Client,
    tournament_viewer: Player,
) -> None:
    """Режим ?new=1 показывает только новые за 7 дней в порядке близости и кнопку «Все турниры»."""
    old_local = _event("old-local", "Старт")
    Tournament.objects.filter(pk=old_local.pk).update(
        created_at=timezone.now() - timedelta(days=10)
    )
    new_far = _event("new-far", "Дальше")
    new_local = _event("new-local", "Старт")
    new_near_padel = _event("new-near-padel", "Ближе")
    Tournament.objects.filter(pk=new_near_padel.pk).update(sport=Sport.PADEL)
    _event("new-completed", "Старт", status=str(TournamentStatus.COMPLETED))

    response = client.get(reverse("tournament_list"), {"new": "1"}, secure=True)

    assert response.status_code == 200
    assert response.context["is_new_only"] is True
    assert response.context["tournaments"] == [new_local, new_near_padel, new_far]
    assert all(t.is_new for t in response.context["tournaments"])
    html = response.content.decode()
    assert "Все турниры" in html
    assert f'href="{reverse("tournament_list")}"' in html
    assert "tournament-card--new" in html
    assert "НОВЫЙ" in html
    assert "old-local" not in html
    assert "new-completed" not in html
    assert (
        html.index("Рядом с вами")
        < html.index("new-local")
        < html.index("В других городах")
        < html.index("new-near-padel")
    )


def test_tournaments_full_list_highlights_only_recent_active_tournaments(
    client: Client,
    tournament_viewer: Player,
) -> None:
    """В общем списке новые активные турниры выделены, а старые и завершённые — нет."""
    old_local = _event("old-local", "Старт")
    Tournament.objects.filter(pk=old_local.pk).update(
        created_at=timezone.now() - timedelta(days=10)
    )
    new_local = _event("new-local", "Старт")
    completed_recent = _event(
        "completed-recent", "Старт", status=str(TournamentStatus.COMPLETED)
    )

    response = client.get(reverse("tournament_list"), secure=True)

    assert response.status_code == 200
    assert response.context["is_new_only"] is False
    by_slug = {t.slug: t for t in response.context["tournaments"]}
    assert by_slug[new_local.slug].is_new is True
    assert by_slug[old_local.slug].is_new is False
    assert by_slug[completed_recent.slug].is_new is False
    html = response.content.decode()
    assert "catalog-new-banner" not in html
    assert html.count("tournament-card__new-badge") == 1


def test_tournaments_when_player_participates_should_show_participating_before_local(
    client: Client,
    tournament_viewer: Player,
) -> None:
    """Турниры игрока идут в разделе «Вы участвуете» выше «Рядом с вами» без дублей."""
    partner = make_player(email_suffix="doubles-partner")
    local_open = _event("local-open", "Старт", status=str(TournamentStatus.UPCOMING))
    near_open = _event("near-open", "Ближе", status=str(TournamentStatus.UPCOMING))
    far_singles = make_tournament(
        name="far-my-singles",
        slug="far-my-singles",
        city="Дальше",
        status=str(TournamentStatus.UPCOMING),
        max_participants=1,
    )
    far_singles.participants.add(tournament_viewer)

    near_doubles = make_tournament(
        name="near-my-doubles",
        slug="near-my-doubles",
        city="Ближе",
        status=str(TournamentStatus.ACTIVE),
        variant=str(TournamentVariant.DOUBLES),
    )
    TournamentTeam.objects.create(
        tournament=near_doubles,
        player1=partner,
        player2=tournament_viewer,
    )

    withdrawn_event = _event(
        "withdrawn-local", "Старт", status=str(TournamentStatus.ACTIVE)
    )
    withdrawn_event.participants.add(tournament_viewer)
    TournamentWithdrawal.objects.create(
        tournament=withdrawn_event,
        player=tournament_viewer,
    )

    completed_my = _event(
        "completed-my", "Дальше", status=str(TournamentStatus.COMPLETED)
    )
    completed_my.participants.add(tournament_viewer)

    response = client.get(reverse("tournament_list"), secure=True)

    assert response.status_code == 200
    assert response.context["tournaments"] == [
        near_doubles,
        far_singles,
        withdrawn_event,
        local_open,
        near_open,
        completed_my,
    ]
    html = response.content.decode()
    assert (
        html.index("Вы участвуете")
        < html.index("near-my-doubles")
        < html.index("far-my-singles")
        < html.index("Рядом с вами")
        < html.index("local-open")
        < html.index("В других городах")
        < html.index("near-open")
    )
    assert html.count('class="tournament-card__title-link">near-my-doubles</a>') == 1
    assert html.count('class="tournament-card__title-link">far-my-singles</a>') == 1
    by_slug = {item.slug: item for item in response.context["tournaments"]}
    assert by_slug["near-my-doubles"].card_action_label == "Вы участвуете"
    assert by_slug["far-my-singles"].card_action_label == "Вы записаны"


def test_tournaments_when_only_local_is_participating_should_keep_empty_local_section(
    client: Client,
    tournament_viewer: Player,
) -> None:
    """Если все местные турниры уже в «Вы участвуете», блок «Рядом с вами» остаётся ниже."""
    my_local = _event("my-local-only", "Старт", status=str(TournamentStatus.UPCOMING))
    my_local.participants.add(tournament_viewer)
    other = _event("other-city-open", "Ближе", status=str(TournamentStatus.UPCOMING))

    response = client.get(reverse("tournament_list"), secure=True)

    assert response.context["tournaments"] == [my_local, other]
    html = response.content.decode()
    assert (
        html.index("Вы участвуете")
        < html.index("my-local-only")
        < html.index("Рядом с вами")
        < html.index("В вашем населённом пункте других подходящих турниров пока нет.")
        < html.index("В других городах")
        < html.index("other-city-open")
    )


def test_tournaments_when_player_without_city_participates_should_show_section_first(
    client: Client,
) -> None:
    """Даже без города в профиле раздел «Вы участвуете» идёт первым."""
    player = make_player(email_suffix="no-city-participant")
    Player.objects.filter(pk=player.pk).update(city="")
    client.force_login(player.user)

    other = _event("other-event", "Дальше", status=str(TournamentStatus.ACTIVE))
    mine = _event("my-event", "Дальше", status=str(TournamentStatus.UPCOMING))
    mine.participants.add(player)

    response = client.get(reverse("tournament_list"), secure=True)

    assert response.context["tournaments"] == [mine, other]
    html = response.content.decode()
    assert (
        html.index("Вы участвуете")
        < html.index("my-event")
        < html.index("Другие турниры")
        < html.index("other-event")
    )
