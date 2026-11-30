"""Интерактивная карта турниров по городам."""

from __future__ import annotations

from datetime import date

from django.test import TestCase, override_settings
from django.urls import reverse

from apps.core.models import City
from apps.tournaments.models import TournamentStatus
from tests.support.factories import make_club, make_tournament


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


class TournamentMapApiTests(TestCase):
    """JSON-данные карты турниров."""

    def setUp(self) -> None:
        _ensure_city("Раменское", 55.567, 38.230)
        _ensure_city("Сочи", 43.5855, 39.7231)

    def test_map_groups_tournaments_by_city(self) -> None:
        """Турниры сгруппированы по городам и содержат ссылки на карточку."""
        club = make_club(name="Клуб Раменское", slug="ramenskoe-club")
        make_tournament(
            name="Кубок Раменского",
            slug="cup-ramenskoe",
            city="Раменское",
            start_date=date(2026, 12, 10),
            club=club,
        )
        make_tournament(
            name="Открытый Раменский",
            slug="open-ramenskoe",
            city="Раменское",
            start_date=date(2026, 12, 12),
            status=TournamentStatus.ACTIVE,
        )

        response = self.client.get(reverse("tournament_map"), secure=True)
        payload = response.json()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(payload), 1)
        city = payload[0]
        self.assertEqual(city["name"], "Раменское")
        self.assertTrue(55.4 < city["lat"] < 55.7)
        self.assertTrue(38.1 < city["lng"] < 38.4)
        self.assertEqual(city["tournaments_total"], 2)
        self.assertEqual(len(city["tournaments"]), 2)
        self.assertIn("city=", city["city_url"])
        first = next(
            item for item in city["tournaments"] if item["name"] == "Кубок Раменского"
        )
        self.assertEqual(
            first["url"], reverse("tournament_detail", args=["cup-ramenskoe"])
        )
        self.assertEqual(first["date"], "10.12.2026")
        self.assertEqual(first["club"], "Клуб Раменское")

    def test_map_returns_every_tournament_in_city(self) -> None:
        """Ограничений на число турниров в балуне нет."""
        for index in range(12):
            make_tournament(
                name=f"Турнир {index}",
                slug=f"tournament-{index}",
                city="Сочи",
            )

        response = self.client.get(reverse("tournament_map"), secure=True)
        payload = response.json()

        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["tournaments_total"], 12)
        self.assertEqual(len(payload[0]["tournaments"]), 12)

    def test_map_applies_filters(self) -> None:
        """Карта учитывает вид спорта и статус."""
        make_tournament(
            name="Теннис в Сочи",
            slug="tennis-sochi",
            city="Сочи",
            sport="tennis",
            status=TournamentStatus.UPCOMING,
        )
        make_tournament(
            name="Падел в Сочи",
            slug="padel-sochi",
            city="Сочи",
            sport="padel",
            status=TournamentStatus.UPCOMING,
        )
        make_tournament(
            name="Отменённый в Сочи",
            slug="cancelled-sochi",
            city="Сочи",
            status=TournamentStatus.CANCELLED,
        )

        payload = self.client.get(
            reverse("tournament_map"), {"sport": "padel"}, secure=True
        ).json()
        self.assertEqual(len(payload), 1)
        self.assertEqual(
            [item["name"] for item in payload[0]["tournaments"]], ["Падел в Сочи"]
        )

        payload = self.client.get(
            reverse("tournament_map"),
            {"sport": "all", "status": TournamentStatus.CANCELLED},
            secure=True,
        ).json()
        self.assertEqual(len(payload), 1)
        self.assertEqual(
            [item["name"] for item in payload[0]["tournaments"]], ["Отменённый в Сочи"]
        )

    def test_map_skips_cities_without_coordinates(self) -> None:
        """Турнир без однозначного города не попадает на карту."""
        make_tournament(
            name="Неизвестный город",
            slug="unknown-city",
            city="Несуществующий Город",
        )

        response = self.client.get(reverse("tournament_map"), secure=True)

        self.assertEqual(response.json(), [])


@override_settings(YANDEX_MAPS_API_KEY="test-map-key")
class TournamentMapPanelTests(TestCase):
    """Раскрывающийся блок карты на странице списка турниров."""

    def test_list_page_renders_map_panel(self) -> None:
        """На странице турниров есть кнопка «Открыть карту» и адрес данных."""
        response = self.client.get(reverse("tournament_list"), secure=True)
        html = response.content.decode()

        self.assertIn("sparring-map-panel", html)
        self.assertIn("Открыть карту", html)
        self.assertIn(reverse("tournament_map"), html)
        self.assertIn('data-map-mode="tournaments"', html)

    def test_map_panel_hidden_without_api_key(self) -> None:
        """Без ключа Яндекс.Карт блок не занимает место на странице."""
        with override_settings(YANDEX_MAPS_API_KEY=""):
            response = self.client.get(reverse("tournament_list"), secure=True)

        self.assertNotIn("sparring-map-panel", response.content.decode())
