"""Модульные тесты международного справочника стран, городов и форм игрока."""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase, TestCase

from apps.core.countries import (
    COUNTRIES_RU,
    COUNTRY_CHOICES,
    DEFAULT_COUNTRY_CODE,
    get_country_flag_css_class,
    get_country_flag_emoji,
    get_country_name,
    normalize_country_code,
    search_international_cities,
)
from apps.core.localities import (
    fetch_yandex_localities,
    locality_tokens,
    parse_yandex_locality,
    several_catalog_cities_message,
)
from apps.core.models import City
from apps.users.forms import PlayerProfileForm, UserRegistrationForm
from apps.users.models import Player, User


class CountryCatalogUnitTestCase(SimpleTestCase):
    """Проверка полноты справочника стран и совместимости со спрайтом флагов."""

    def test_default_country_is_russian_federation_first(self) -> None:
        """По умолчанию первой страной идёт «Российская Федерация» (RU)."""
        self.assertEqual(DEFAULT_COUNTRY_CODE, "RU")
        self.assertEqual(COUNTRIES_RU["RU"], "Российская Федерация")
        self.assertEqual(COUNTRY_CHOICES[0], ("RU", "Российская Федерация"))

    def test_all_countries_have_intl_tel_input_flag_css(self) -> None:
        """Каждая страна справочника обеспечена флагом в intlTelInput.min.css."""
        css_path = (
            Path(settings.BASE_DIR)
            / "static/vendor/intl-tel-input/css/intlTelInput.min.css"
        )
        css = css_path.read_text(encoding="utf-8")
        css_codes = {
            match.group(1).upper()
            for match in re.finditer(r"\.iti__([a-z]{2})\{--iti-flag-offset:", css)
        }
        missing = set(COUNTRIES_RU) - css_codes
        self.assertEqual(missing, set())

    def test_country_helpers_normalize_codes_and_names(self) -> None:
        """Хелперы корректно нормализуют ISO-коды, синонимы, названия и флаги."""
        self.assertEqual(normalize_country_code("by"), "BY")
        self.assertEqual(normalize_country_code("Россия"), "RU")
        self.assertEqual(normalize_country_code("Белоруссия"), "BY")
        self.assertEqual(normalize_country_code(""), "RU")
        self.assertEqual(get_country_name("RU"), "Российская Федерация")
        self.assertEqual(get_country_name("KZ"), "Казахстан")
        self.assertEqual(get_country_flag_css_class("rs"), "iti__flag iti__rs")
        self.assertEqual(get_country_flag_emoji("RU"), "🇷🇺")

    def test_search_international_cities_prioritizes_selected_country(self) -> None:
        """При выбранной стране её города идут первыми в подсказках."""
        hits_by = search_international_cities("бр", country_code="BY")
        self.assertTrue(hits_by)
        self.assertEqual(hits_by[0]["name"], "Брест")
        self.assertEqual(hits_by[0]["country"], "BY")


class InternationalLocalitiesUnitTestCase(TestCase):
    """Разбор зарубежных городов и геокодирование без жёсткой привязки к РФ."""

    def test_country_tail_is_not_treated_as_second_city(self) -> None:
        """Хвост вида «Минск, Беларусь» не считается двумя разными городами."""
        City.objects.create(name="Минск", region="Беларусь")
        self.assertEqual(locality_tokens("Минск, Беларусь"), ["минск"])
        self.assertEqual(several_catalog_cities_message("Минск, Беларусь"), "")

    def test_parse_yandex_foreign_locality_extracts_country_region(self) -> None:
        """Для зарубежного города из ответа Яндекса извлекается страна/область."""
        geo = {
            "name": "Минск",
            "description": "Беларусь",
            "Point": {"pos": "27.561831 53.902284"},
            "metaDataProperty": {
                "GeocoderMetaData": {
                    "kind": "locality",
                    "AddressDetails": {
                        "Country": {
                            "CountryNameCode": "BY",
                            "CountryName": "Беларусь",
                            "AdministrativeArea": {
                                "AdministrativeAreaName": "Минск",
                            },
                        }
                    },
                }
            },
        }
        parsed = parse_yandex_locality(geo)
        assert parsed is not None
        self.assertEqual(parsed["name"], "Минск")
        self.assertEqual(parsed["region"], "Беларусь")

    def test_fetch_yandex_localities_uses_selected_country_instead_of_russia(
        self,
    ) -> None:
        """Геокодер использует выбранную страну и не подставляет «Россия» насильно."""
        with patch(
            "apps.courts.geocoder._request_yandex", return_value=[]
        ) as mock_request:
            fetch_yandex_localities("Минск", api_key="key", country_code="BY")
            mock_request.assert_called_once()
            self.assertEqual(mock_request.call_args[0][0], "Минск, Беларусь")

        with patch(
            "apps.courts.geocoder._request_yandex", return_value=[]
        ) as mock_world:
            fetch_yandex_localities("Белград", api_key="key")
            mock_world.assert_called_once()
            self.assertEqual(mock_world.call_args[0][0], "Белград")


class InternationalFormsUnitTestCase(TestCase):
    """Формы регистрации и профиля поддерживают выбор страны и национальные номера."""

    def test_registration_form_defaults_country_to_ru_and_syncs_phone_region(
        self,
    ) -> None:
        """Форма регистрации по умолчанию ставит RU и валидирует национальный номер выбранной страны."""
        unbound = UserRegistrationForm()
        self.assertEqual(unbound.fields["country"].initial, "RU")
        self.assertEqual(
            unbound.fields["country"].widget.attrs.get("data-sync-phone"),
            "#id_phone",
        )

        form = UserRegistrationForm(
            data={
                "first_name": "Алексей",
                "last_name": "Минский",
                "email": "by-player@test.local",
                "country": "BY",
                "city": "Минск",
                "phone": "29 123-45-67",
                "birth_date": "1995-05-15",
                "ntrp_level": "3.50",
                "password": "StrongPassword123",
                "password_confirm": "StrongPassword123",
                "agree_legal": True,
                "agree_terms": True,
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["country"], "BY")
        self.assertEqual(form.cleaned_data["phone"], "+375291234567")

    def test_registration_form_rejects_unknown_country_code(self) -> None:
        """Неизвестный ISO-код страны отклоняется валидацией формы регистрации."""
        form = UserRegistrationForm(
            data={
                "first_name": "Алексей",
                "last_name": "Тестов",
                "email": "invalid-country@test.local",
                "country": "ZZ",
                "city": "Минск",
                "phone": "+375291234567",
                "birth_date": "1995-05-15",
                "ntrp_level": "3.50",
                "password": "StrongPassword123",
                "password_confirm": "StrongPassword123",
                "agree_legal": True,
                "agree_terms": True,
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("country", form.errors)

    def test_profile_form_saves_country_and_normalizes_national_phone(self) -> None:
        """Форма редактирования профиля сохраняет страну и нормализует телефон по ней."""
        user = User.objects.create_user(
            email="profile-rs@test.local",
            password="StrongPassword123",
            first_name="Марко",
            last_name="Петрович",
        )
        player = Player.objects.create(user=user, city="Москва")
        form = PlayerProfileForm(
            data={
                "first_name": "Марко",
                "last_name": "Петрович",
                "email": "profile-rs@test.local",
                "country": "RS",
                "city": "Белград",
                "phone": "60 1234567",
                "birth_date": "1992-03-10",
                "gender": "",
                "forehand": "",
                "bio": "",
                "telegram": "",
                "whatsapp": "",
                "max_contact": "",
            },
            instance=player,
            user=user,
        )
        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        user.refresh_from_db()
        self.assertEqual(saved.country, "RS")
        self.assertEqual(saved.city, "Белград")
        self.assertEqual(user.phone, "+381601234567")
