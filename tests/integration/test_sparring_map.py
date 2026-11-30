"""Карта спаррингов и игроков по городам."""

from datetime import date

from django.test import TestCase, override_settings
from django.urls import reverse

from apps.core.models import City
from apps.sparring.models import (
    DoublesMatchRequest,
    DoublesMatchRequestStatus,
    SparringRequest,
)
from apps.users.models import Player
from tests.support.factories import make_subscription, make_user


def _ensure_city(name: str, lat: float, lng: float) -> City:
    """Создать или обновить населённый пункт с координатами.

    Args:
        name: Название города.
        lat: Широта.
        lng: Долгота.

    Returns:
        City: Запись справочника с координатами.
    """
    city = City.objects.filter(name=name).first()
    if city is None:
        return City.objects.create(name=name, lat=lat, lng=lng)
    city.lat = lat
    city.lng = lng
    city.save(update_fields=["lat", "lng"])
    return city


def _player(email: str, first_name: str, last_name: str, city: str) -> Player:
    """Создать подтверждённого игрока с городом.

    Args:
        email: Адрес почты пользователя.
        first_name: Имя.
        last_name: Фамилия.
        city: Населённый пункт профиля.

    Returns:
        Player: Созданный игрок.
    """
    user = make_user(email=email, first_name=first_name, last_name=last_name)
    return Player.objects.create(
        user=user,
        city=city,
        is_verified=True,
        birth_date=date(1990, 1, 1),
    )


class SparringRequestsMapTests(TestCase):
    """Карта показывает активные заявки, сгруппированные по городам."""

    def setUp(self) -> None:
        _ensure_city("Раменское", 55.567, 38.230)
        _ensure_city("Сочи", 43.585, 39.723)
        self.author = _player("map-author@test.local", "Иван", "Заявкин", "Раменское")
        self.other = _player("map-other@test.local", "Пётр", "Сочинский", "Сочи")

    def test_map_groups_active_requests_and_skips_closed(self) -> None:
        """Закрытые заявки не попадают на карту, активные — в свой город."""
        SparringRequest.objects.create(
            player=self.author,
            city="Раменское",
            description="Ищу соперника",
            is_friendly=True,
        )
        SparringRequest.objects.create(
            player=self.other,
            city="Сочи",
            description="Закрытая заявка",
            status=SparringRequest.Status.CLOSED,
        )

        response = self.client.get(reverse("sparring_map"), secure=True)

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload), 1)
        city = payload[0]
        self.assertEqual(city["name"], "Раменское")
        self.assertEqual(city["requests_total"], 1)
        self.assertTrue(city["requests"][0]["is_friendly"])
        self.assertEqual(city["requests"][0]["author"], "Иван Заявкин")
        self.assertIn("city=", city["city_url"])

    def test_map_filters_requests_by_sport(self) -> None:
        """Фильтр вида спорта не смешивает теннис и падел."""
        SparringRequest.objects.create(
            player=self.author,
            city="Раменское",
            description="Теннис",
            sport="tennis",
        )
        SparringRequest.objects.create(
            player=self.author,
            city="Раменское",
            description="Падел",
            sport="padel",
        )

        response = self.client.get(
            reverse("sparring_map"), {"sport": "padel"}, secure=True
        )

        payload = response.json()
        self.assertEqual(payload[0]["requests_total"], 1)
        self.assertEqual(payload[0]["requests"][0]["kind"], "singles")

    def test_map_includes_open_doubles_requests(self) -> None:
        """Парные заявки попадают на карту, отменённые — нет."""
        DoublesMatchRequest.objects.create(
            created_by=self.author,
            city="Раменское",
            description="Ищу пару",
        )
        DoublesMatchRequest.objects.create(
            created_by=self.author,
            city="Раменское",
            description="Отменена",
            status=DoublesMatchRequestStatus.CANCELLED,
        )

        response = self.client.get(reverse("sparring_map"), secure=True)

        payload = response.json()
        self.assertEqual(payload[0]["requests_total"], 1)
        self.assertEqual(payload[0]["requests"][0]["kind"], "classic")
        self.assertEqual(payload[0]["requests"][0]["label"], "Парный 2×2")


class SparringPlayersMapTests(TestCase):
    """Карта приглашений отмечает свой город и исключает зрителя."""

    def setUp(self) -> None:
        _ensure_city("Раменское", 55.567, 38.230)
        _ensure_city("Сочи", 43.585, 39.723)
        self.viewer_user = make_user(
            email="map-viewer@test.local",
            first_name="Иван",
            last_name="Зритель",
        )
        self.viewer = Player.objects.create(
            user=self.viewer_user,
            city="Раменское",
            is_verified=True,
            birth_date=date(1990, 1, 1),
        )
        self.viewer_user.phone = "+79990005566"
        self.viewer_user.save(update_fields=["phone"])
        make_subscription(
            self.viewer_user,
            tier_name="map-silver",
            tier_kwargs={"has_sparring": True},
        )
        self.local = _player("map-local@test.local", "Анна", "Раменская", "Раменское")
        self.remote = _player("map-remote@test.local", "Пётр", "Сочинский", "Сочи")
        self.client.force_login(self.viewer_user)

    def test_players_map_marks_local_city_and_excludes_viewer(self) -> None:
        """Свой город помечен, зритель отсутствует среди игроков."""
        response = self.client.get(reverse("sparring_invite_map"), secure=True)

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        by_name = {city["name"]: city for city in payload}
        self.assertTrue(by_name["Раменское"]["is_local"])
        self.assertFalse(by_name["Сочи"]["is_local"])
        local_ids = {player["id"] for player in by_name["Раменское"]["players"]}
        self.assertIn(self.local.pk, local_ids)
        self.assertNotIn(self.viewer.pk, local_ids)
        remote_ids = {player["id"] for player in by_name["Сочи"]["players"]}
        self.assertIn(self.remote.pk, remote_ids)

    def test_players_map_returns_every_player_in_city(self) -> None:
        """Балун получает всех игроков города, а не только первые восемь."""
        for index in range(12):
            _player(
                f"map-extra-{index}@test.local",
                f"Игрок{index}",
                "Раменский",
                "Раменское",
            )

        response = self.client.get(reverse("sparring_invite_map"), secure=True)

        payload = response.json()
        local = next(city for city in payload if city["is_local"])
        self.assertEqual(local["players_total"], 13)
        self.assertEqual(len(local["players"]), local["players_total"])

    def test_players_map_requires_sparring_access(self) -> None:
        """Без подписки карта приглашений недоступна."""
        subscription = self.viewer_user.subscription
        subscription.tier.has_sparring = False
        subscription.tier.save(update_fields=["has_sparring"])

        response = self.client.get(reverse("sparring_invite_map"), secure=True)

        self.assertEqual(response.status_code, 403)


@override_settings(YANDEX_MAPS_API_KEY="test-map-key")
class SparringMapPanelTests(TestCase):
    """Раскрывающийся блок карты рендерится на обеих страницах."""

    def setUp(self) -> None:
        _ensure_city("Раменское", 55.567, 38.230)
        self.user = make_user(
            email="panel-viewer@test.local",
            first_name="Иван",
            last_name="Панельный",
        )
        self.player = Player.objects.create(
            user=self.user,
            city="Раменское",
            is_verified=True,
            birth_date=date(1990, 1, 1),
        )
        self.user.phone = "+79990007788"
        self.user.save(update_fields=["phone"])
        make_subscription(
            self.user,
            tier_name="panel-silver",
            tier_kwargs={"has_sparring": True},
        )
        self.client.force_login(self.user)

    def test_list_page_renders_requests_map_panel(self) -> None:
        """На ленте заявок есть кнопка «Открыть карту» и адрес данных."""
        response = self.client.get(reverse("sparring_list"), secure=True)
        html = response.content.decode()

        self.assertIn("sparring-map-panel", html)
        self.assertIn("Открыть карту", html)
        self.assertIn(reverse("sparring_map"), html)
        self.assertIn('data-map-mode="requests"', html)

    def test_invite_page_renders_players_map_panel(self) -> None:
        """На странице приглашения карта открывается в режиме игроков."""
        response = self.client.get(reverse("sparring_invite"), secure=True)
        html = response.content.decode()

        self.assertIn('data-map-mode="players"', html)
        self.assertIn(reverse("sparring_invite_map"), html)
        self.assertIn('data-map-viewer-lat="55.567"', html)

    def test_map_panel_hidden_without_api_key(self) -> None:
        """Без ключа Яндекс.Карт блок не занимает место на странице."""
        with override_settings(YANDEX_MAPS_API_KEY=""):
            response = self.client.get(reverse("sparring_list"), secure=True)

        self.assertNotIn("sparring-map-panel", response.content.decode())
