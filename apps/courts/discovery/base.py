"""Общие типы, фильтрация и утилиты для провайдеров автопоиска кортов."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# Поисковые запросы в зависимости от вида спорта.
SPORT_QUERIES: dict[str, tuple[str, ...]] = {
    "tennis": ("теннисный корт", "теннисный клуб"),
    "padel": ("падел корт", "падел клуб"),
    "both": ("теннисный корт", "теннисный клуб", "падел корт"),
}

# Ключевые слова для отсева нерелевантных организаций (настольный теннис, магазины и т. д.).
EXCLUDE_KEYWORDS: tuple[str, ...] = (
    "настольн",
    "пинг-понг",
    "ping-pong",
    "ping pong",
    "магазин",
    "ремонт ракеток",
    "стрингер",
)

_WA_DIGITS_RE = re.compile(r"\d+")


class OrgSearchError(RuntimeError):
    """Базовая ошибка запроса к внешнему API поиска организаций."""


@dataclass(slots=True)
class DiscoveredOrg:
    """Сырая организация, найденная в справочнике (2ГИС / Яндекс Поиск)."""

    external_id: str
    name: str
    city: str
    address: str
    full_address: str = ""
    district: str = ""
    latitude: float | None = None
    longitude: float | None = None
    phone: str = ""
    whatsapp: str = ""
    website: str = ""
    working_hours: str = ""
    categories: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)
    external_source: str = "yandex_search"


def strip_city_prefix_from_address(full_address: str, city: str) -> str:
    """Убрать «Россия, ..., <город>, » из полного адреса для чистого поля address."""
    raw = (full_address or "").strip()
    if not raw:
        return ""
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    city_low = (city or "").strip().lower()
    cleaned: list[str] = []
    skip_until_after_city = False
    for idx, part in enumerate(parts):
        low = part.lower().removeprefix("г. ").removeprefix("город ").strip()
        if low == city_low:
            cleaned = parts[idx + 1 :]
            skip_until_after_city = True
            break
    if skip_until_after_city and cleaned:
        return ", ".join(cleaned)
    filtered = [
        p
        for p in parts
        if p.lower() not in ("россия", "russia")
        and not p.lower().endswith(" область")
        and not p.lower().endswith(" край")
        and not p.lower().startswith("республика ")
    ]
    return ", ".join(filtered) if filtered else raw


def is_relevant_org(name: str, categories: list[str]) -> bool:
    """Отсечь настольный теннис, магазины инвентаря и прочий нерелевантный шум."""
    haystack = f"{name} {' '.join(categories)}".lower()
    return not any(bad in haystack for bad in EXCLUDE_KEYWORDS)


def normalize_website_url(raw: str) -> str:
    """Привести URL сайта к каноническому виду с протоколом."""
    url = (raw or "").strip()
    if not url:
        return ""
    if "://" not in url:
        url = f"https://{url}"
    return url[:500]


def normalize_whatsapp_contact(raw: str) -> str:
    """Извлечь номер WhatsApp из ссылки wa.me или строки телефона (до 20 символов)."""
    value = (raw or "").strip()
    if not value:
        return ""
    digits = "".join(_WA_DIGITS_RE.findall(value))
    if len(digits) < 10 or len(digits) > 15:
        return ""
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    return f"+{digits}"[:20]
