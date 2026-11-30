"""Поиск в админке кортов: по названию, городу и адресу."""

import unittest

from django.contrib.admin.sites import AdminSite
from django.db import connection
from django.test import RequestFactory, TestCase

from apps.courts.admin import CourtAdmin
from apps.courts.models import Court


class CourtAdminSearchTestCase(TestCase):
    """Строка поиска в списке кортов ищет также по городу."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.sochi = Court.objects.create(
            name="Теннисный клуб «Ривьера»",
            slug="riviera",
            city="Сочи",
            address="ул. Черноморская, 3",
        )
        cls.moscow = Court.objects.create(
            name="Корт «Сокольники»",
            slug="sokolniki",
            city="Москва",
            address="ул. Сокольнический Вал, 1",
        )

    def setUp(self) -> None:
        self.admin = CourtAdmin(Court, AdminSite())
        self.request = RequestFactory().get("/admin/courts/court/")

    def _search(self, term: str) -> list[Court]:
        queryset, _ = self.admin.get_search_results(
            self.request, Court.objects.all(), term
        )
        return list(queryset)

    def test_search_by_city(self) -> None:
        self.assertEqual(self._search("Сочи"), [self.sochi])

    @unittest.skipUnless(
        connection.vendor == "postgresql",
        "SQLite LIKE не сравнивает кириллицу без учёта регистра",
    )
    def test_search_by_city_is_case_insensitive(self) -> None:
        self.assertEqual(self._search("сочи"), [self.sochi])

    def test_search_by_name_still_works(self) -> None:
        self.assertEqual(self._search("Сокольники"), [self.moscow])

    def test_search_by_address_still_works(self) -> None:
        self.assertEqual(self._search("Черноморская"), [self.sochi])
