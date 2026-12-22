"""Проверка подключения автодополнения населённых пунктов на формах Django Admin."""

from datetime import date

import pytest
from django.test import Client
from django.urls import reverse

from apps.juniors.models import ChildProfile
from apps.users.models import Player, User

pytestmark = pytest.mark.django_db


def test_admin_city_forms_include_city_autocomplete(client: Client) -> None:
    """Страницы админки с полем ``city`` подключают ``js/city_autocomplete.js``."""
    admin_user = User.objects.create_superuser(email="city-admin@example.test")
    player_user = User.objects.create_user(email="player-city@example.test")
    player, _ = Player.objects.get_or_create(user=player_user)
    child = ChildProfile.objects.create(
        first_name="Иван",
        last_name="Иванов",
        birth_date=date(2016, 5, 10),
        city="Бердск",
        gender="male",
    )

    client.force_login(admin_user)

    urls = [
        reverse("admin:users_player_add"),
        reverse("admin:users_player_change", args=[player.pk]),
        reverse("admin:courts_courtapplication_add"),
        reverse("admin:sparring_sparringrequest_add"),
        reverse("admin:sparring_doublesmatchrequest_add"),
        reverse("admin:juniors_juniortournament_add"),
        reverse("admin:juniors_profile_support", args=[child.pk]),
    ]

    for url in urls:
        response = client.get(url, secure=True)
        assert response.status_code == 200, url
        body = response.content.decode("utf-8")
        assert 'name="city"' in body, url
        assert "js/city_autocomplete.js" in body, url
