"""Справка по спаррингам, страница «Правила спаррингов» и предупреждение в матче."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.content.models import RulesSection
from apps.tournaments.models import Match, Tournament
from tests.support.factories import make_player

pytestmark = pytest.mark.django_db


def test_sparring_help_dialog_matches_rules_and_links_full_page(
    client: Client,
) -> None:
    """Справка на /sparring/ содержит актуальные правила и ссылку на вкладку в «Правилах»."""
    response = client.get(reverse("sparring_list"), secure=True)
    assert response.status_code == 200
    html = response.content.decode()

    rules_url = f"{reverse('rules')}#sparring-rules"
    assert f'href="{rules_url}"' in html
    assert "Полные правила спаррингов" in html
    assert "результат применяется сразу" in html
    assert "3 часа" in html
    assert "−40 очков рейтинга" in html
    assert "1 FT" in html
    assert "3 FT" in html
    assert "6 часов" not in html
    assert "6 ч" not in html


def test_sparring_rules_tab_is_public_and_editable_via_rules_section(
    client: Client,
) -> None:
    """Раздел «Правила спаррингов» доступен на /rules/ и редактируется через RulesSection."""
    section = RulesSection.objects.get(slug="sparring_rules")
    assert section.title == "Правила спаррингов"
    assert "48 часов" in section.body

    response = client.get(reverse("rules"), secure=True)
    assert response.status_code == 200
    html = response.content.decode()

    assert 'data-tab="sparring-rules"' in html
    assert 'id="sparring-rules"' in html
    assert "Правила спаррингов" in html
    assert "48 часов" in html
    assert "3 часа" in html
    assert "−40 очков рейтинга" in html
    assert "FAN-token" in html

    section.body = '<h2 class="rules-doc__title">Обновлённые правила спаррингов</h2>'
    section.save(update_fields=["body"])
    updated_html = client.get(reverse("rules"), secure=True).content.decode()
    assert "Обновлённые правила спаррингов" in updated_html


def test_match_detail_hides_walkover_penalty_warning_for_sparring(
    client: Client,
) -> None:
    """В спарринге вместо штрафа Walkover показывается предупреждение об отмене через 3 дня."""
    p1 = make_player(email_suffix="sparring-warn-1")
    p2 = make_player(email_suffix="sparring-warn-2")
    match = Match.objects.create(
        match_type=Match.MatchType.SPARRING,
        player1=p1,
        player2=p2,
        status=Match.MatchStatus.SCHEDULED,
        deadline=timezone.now() + timedelta(days=5),
    )
    client.force_login(p1.user)

    response = client.get(reverse("match_detail", args=[match.pk]), secure=True)
    assert response.status_code == 200
    html = response.content.decode()

    assert "Walkover (неявка: −40 очков каждому)" not in html
    assert "в течение 3 дней после дедлайна, спарринг отменяется" in html


def test_match_detail_keeps_walkover_penalty_warning_for_tournament(
    client: Client,
) -> None:
    """В турнирном матче предупреждение о Walkover −40 остаётся на месте."""
    p1 = make_player(email_suffix="tourn-warn-1")
    p2 = make_player(email_suffix="tourn-warn-2")
    tournament = Tournament.objects.create(
        name="Тестовый турнир",
        slug="test-warn-tournament",
        city="Москва",
        start_date=timezone.localdate(),
    )
    match = Match.objects.create(
        tournament=tournament,
        match_type=Match.MatchType.TOURNAMENT,
        player1=p1,
        player2=p2,
        status=Match.MatchStatus.SCHEDULED,
        deadline=timezone.now() + timedelta(days=5),
    )
    client.force_login(p1.user)

    response = client.get(reverse("match_detail", args=[match.pk]), secure=True)
    assert response.status_code == 200
    html = response.content.decode()

    assert "Walkover (неявка: −40 очков каждому)" in html
    assert "спарринг отменяется" not in html
