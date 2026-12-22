"""Утилиты нормализации и отображения контактных данных."""

from __future__ import annotations

import re

import phonenumbers

DEFAULT_PHONE_REGION = "RU"
_PHONE_ALLOWED_RE = re.compile(r"[+\d\s().\-]+")


def normalize_phone(
    value: str | None,
    default_region: str = DEFAULT_PHONE_REGION,
) -> str | None:
    """Нормализует номер телефона любой страны к формату E.164 (+<код><номер>).

    Args:
        value: Номер в международном или национальном формате.
        default_region: Регион ISO 3166-1 alpha-2 для номеров без кода страны.

    Returns:
        str | None: Номер в формате E.164 либо None, если номер некорректен.
    """
    if not value:
        return None
    raw = value.strip()
    if not raw or not _PHONE_ALLOWED_RE.fullmatch(raw):
        return None
    region = None if raw.startswith("+") else default_region
    try:
        parsed = phonenumbers.parse(raw, region)
    except phonenumbers.NumberParseException:
        return None
    if not phonenumbers.is_valid_number(parsed):
        return None
    return str(phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164))


def normalize_russian_phone(value: str | None) -> str | None:
    """Нормализует российский номер телефона к формату +7XXXXXXXXXX."""
    if not value:
        return None
    digits = "".join(ch for ch in value if ch.isdigit())
    if digits.startswith("8") and len(digits) == 11:
        digits = "7" + digits[1:]
    elif digits.startswith("7") and len(digits) == 11:
        pass
    elif len(digits) == 10:
        digits = "7" + digits
    else:
        return None
    return f"+{digits}"


def format_russian_phone(value: str | None) -> str | None:
    """Привести российский номер к читаемому виду «+7 (999) 123-45-67».

    Возвращает ``None``, если номер не удаётся распознать как российский:
    вызывающий код сам решает, показать исходную строку или подсказку об ошибке.
    """
    phone = normalize_russian_phone(value)
    if not phone:
        return None
    digits = phone[1:]
    return f"+{digits[0]} ({digits[1:4]}) {digits[4:7]}-{digits[7:9]}-{digits[9:11]}"


def build_whatsapp_url(value: str | None) -> str | None:
    """Возвращает ссылку wa.me для переданного номера телефона."""
    phone = normalize_phone(value)
    if not phone:
        return None
    return f"https://wa.me/{phone.lstrip('+')}"


def build_telegram_url(value: str | None) -> str | None:
    """Возвращает ссылку на Telegram по username."""
    if not value:
        return None
    username = value.strip().lstrip("@")
    return f"https://t.me/{username}" if username else None


def normalize_max_contact(value: str | None) -> str:
    """Нормализует контакт MAX, сохраняя ссылку или приводя номер к формату +7."""
    raw = (value or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        return raw
    phone = normalize_russian_phone(raw)
    if phone:
        return phone
    return raw


def build_max_url(value: str | None) -> str | None:
    """Возвращает URL для MAX, если контакт задан ссылкой."""
    contact = normalize_max_contact(value)
    return contact if contact.startswith(("http://", "https://")) else None


def get_max_display_contact(value: str | None) -> str | None:
    """Возвращает нормализованное отображаемое значение контакта MAX."""
    contact = normalize_max_contact(value)
    return contact or None
