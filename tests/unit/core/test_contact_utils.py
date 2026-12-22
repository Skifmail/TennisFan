"""Тесты нормализации и показа телефонных номеров."""

from __future__ import annotations

from django.test import SimpleTestCase

from apps.core.contact_utils import (
    build_whatsapp_url,
    format_russian_phone,
    normalize_phone,
    normalize_russian_phone,
)


class NormalizeRussianPhoneTests(SimpleTestCase):
    """Проверка приведения российских номеров к формату +7XXXXXXXXXX."""

    def test_accepts_common_formats(self) -> None:
        """Номера с 8, 7 и десятью цифрами приводятся к одному виду."""
        for raw in (
            "89163890886",
            "+7 916 389-08-86",
            "8 (916) 389-08-86",
            "9163890886",
            "+79163890886",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_russian_phone(raw), "+79163890886")

    def test_returns_none_for_wrong_length(self) -> None:
        """Лишние или недостающие цифры не считаются корректным номером."""
        for raw in ("+792725290658", "12345", "", None):
            with self.subTest(raw=raw):
                self.assertIsNone(normalize_russian_phone(raw))

    def test_format_russian_phone_builds_readable_value(self) -> None:
        """Читаемый вид номера содержит код и группы цифр."""
        self.assertEqual(format_russian_phone("8 916 389 08 86"), "+7 (916) 389-08-86")

    def test_format_russian_phone_returns_none_for_invalid(self) -> None:
        """Невалидный номер не форматируется."""
        self.assertIsNone(format_russian_phone("+792725290658"))


class NormalizeInternationalPhoneTests(SimpleTestCase):
    """Международные номера приводятся к E.164 и дают рабочие ссылки."""

    def test_foreign_numbers_normalized_to_e164(self) -> None:
        """Номера разных стран сохраняют свой код и приводятся к E.164."""
        cases = {
            "+33 6 12 34 56 78": "+33612345678",
            "+44 20 7946 0958": "+442079460958",
            "+1 604 401 1234": "+16044011234",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_phone(raw), expected)

    def test_international_input_without_plus_rejected(self) -> None:
        """Без кода страны номер трактуется как российский и не проходит."""
        self.assertIsNone(normalize_phone("33 6 12 34 56 78"))

    def test_whatsapp_link_supports_foreign_numbers(self) -> None:
        """Ссылка wa.me строится и для нена российского номера."""
        self.assertEqual(
            build_whatsapp_url("+33 6 12 34 56 78"),
            "https://wa.me/33612345678",
        )
