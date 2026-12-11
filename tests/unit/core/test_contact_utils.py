"""Тесты нормализации и показа телефонных номеров."""

from __future__ import annotations

from django.test import SimpleTestCase

from apps.core.contact_utils import format_russian_phone, normalize_russian_phone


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
