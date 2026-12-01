"""Фильтр кортов по городам в админке: поиск, мультивыбор, сохранение GET-параметров."""

from __future__ import annotations

from django.contrib.admin.sites import AdminSite
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse

from apps.courts.admin import CourtAdmin, CourtCityListFilter
from apps.courts.models import Court
from apps.users.models import User


class CourtCityFilterTestCase(TestCase):
    """Список кортов фильтруется по одному или нескольким городам."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.moscow_riviera = Court.objects.create(
            name="Корт «Сокольники»",
            slug="sokolniki",
            city="Москва",
            address="ул. Сокольнический Вал, 1",
        )
        cls.moscow_luzhniki = Court.objects.create(
            name="Дворец тенниса Лужники",
            slug="luzhniki",
            city="Москва",
            address="ул. Лужники, 24",
        )
        cls.sochi = Court.objects.create(
            name="Теннисный клуб «Ривьера»",
            slug="riviera",
            city="Сочи",
            address="ул. Черноморская, 3",
        )
        cls.balashikha = Court.objects.create(
            name="Корт «Балашиха Арена»",
            slug="balashikha-arena",
            city="Балашиха",
            address="ул. Спортивная, 5",
        )

    def setUp(self) -> None:
        self.client = Client()
        self.admin_user = User.objects.create_superuser(
            email="court-filter@test.local",
            password="testpass123",
            first_name="Админ",
            last_name="Кортов",
        )
        self.client.force_login(self.admin_user)
        self.url = reverse("admin:courts_court_changelist")

    def _result_names(self, response) -> set[str]:
        return set(response.context["cl"].result_list.values_list("name", flat=True))

    def test_without_filter_shows_all_courts(self) -> None:
        response = self.client.get(self.url, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self._result_names(response),
            {
                self.moscow_riviera.name,
                self.moscow_luzhniki.name,
                self.sochi.name,
                self.balashikha.name,
            },
        )

    def test_filter_by_single_city(self) -> None:
        response = self.client.get(self.url, {"city": "Сочи"}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._result_names(response), {self.sochi.name})

    def test_filter_by_multiple_cities(self) -> None:
        response = self.client.get(self.url, {"city": ["Москва", "Сочи"]}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self._result_names(response),
            {self.moscow_riviera.name, self.moscow_luzhniki.name, self.sochi.name},
        )

    def test_widget_allows_search_and_multiple_selection(self) -> None:
        response = self.client.get(self.url, {"city": "Сочи"}, secure=True)
        self.assertContains(response, 'class="court-city-filter__select"')
        self.assertContains(response, "multiple")
        self.assertContains(response, 'data-placeholder="Например: Москва"')
        self.assertContains(response, '<option value="Сочи" selected>Сочи</option>')
        self.assertContains(response, '<option value="Москва">Москва</option>')
        self.assertContains(response, "Применить")
        self.assertContains(response, "Сбросить")

    def test_filter_preserves_other_get_params_and_resets_pagination(self) -> None:
        request = RequestFactory().get(
            self.url,
            {"city": ["Сочи", "Москва"], "q": "корт", "p": "3"},
        )
        spec = CourtCityListFilter(
            request,
            dict(request.GET.lists()),
            Court,
            CourtAdmin(Court, AdminSite()),
        )
        self.assertEqual(spec.selected_cities, ["Сочи", "Москва"])
        self.assertIn(("q", "корт"), spec.hidden_params)
        self.assertNotIn("city", {key for key, _ in spec.hidden_params})
        self.assertNotIn("p", {key for key, _ in spec.hidden_params})
        self.assertEqual(spec.reset_url, f"{self.url}?q=%D0%BA%D0%BE%D1%80%D1%82")

    def test_lookups_contain_distinct_sorted_cities(self) -> None:
        request = RequestFactory().get(self.url)
        spec = CourtCityListFilter(
            request,
            {},
            Court,
            CourtAdmin(Court, AdminSite()),
        )
        self.assertEqual(
            [value for value, _ in spec.lookup_choices],
            ["Балашиха", "Москва", "Сочи"],
        )
