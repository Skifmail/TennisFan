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

# Ключевые слова, подтверждающие профиль организации по виду спорта.
TENNIS_KEYWORDS: tuple[str, ...] = ("теннис", "tennis")
PADEL_KEYWORDS: tuple[str, ...] = ("падел", "padel")

# Какие виды спорта принимаются для каждого значения venue_sport.
_VENUE_SUPPORTED_SPORTS: dict[str, frozenset[str]] = {
    "tennis": frozenset({"tennis"}),
    "padel": frozenset({"padel"}),
    "both": frozenset({"tennis", "padel"}),
}

_WA_DIGITS_RE = re.compile(r"\d+")

# Служебные значения, которые справочники иногда возвращают вместо адреса.
_PLACEHOLDER_ADDRESS_VALUES: frozenset[str] = frozenset(
    {
        "объект",
        "объект не указан",
        "без адреса",
        "адрес не указан",
        "адрес отсутствует",
        "нет",
        "не указан",
        "n/a",
        "-",
        "—",
        ".",
    }
)


# Единый размер логической страницы пагинации (1 стр. = 10 организаций)
# и верхний предел стартовой страницы для всех провайдеров автопоиска.
DISCOVERY_PAGE_SIZE = 10
DISCOVERY_MAX_START_PAGE = 50


class OrgSearchError(RuntimeError):
    """Базовая ошибка запроса к внешнему API поиска организаций."""


@dataclass(slots=True)
class OrgSearchStats:
    """Метаданные пагинации и пропуска уже существующих за один поиск.

    Attributes:
        start_page: Стартовая логическая страница (1-based, 1 стр. = 10 орг.).
        last_page: Последняя затронутая логическая страница (0, если ничего не загружено).
        next_page: Рекомендуемая стартовая страница для продолжения, либо None.
        pages_fetched: Количество выполненных постраничных запросов к API.
        has_more: Есть ли в справочнике ещё непросмотренные организации.
        api_total: Общее число результатов по оценке API (если провайдер вернул его).
        skipped_existing: Сколько организаций пропущено фильтром существующих.
        hit_page_limit: Упёрлись ли в ограничение пагинации тарифа/API.
        note: Человекочитаемое пояснение по границам выдачи.
    """

    start_page: int = 1
    last_page: int = 0
    next_page: int | None = None
    pages_fetched: int = 0
    has_more: bool = False
    api_total: int | None = None
    skipped_existing: int = 0
    hit_page_limit: bool = False
    note: str = ""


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
    for idx, part in enumerate(parts):
        low = part.lower().removeprefix("г. ").removeprefix("город ").strip()
        if low == city_low:
            cleaned = parts[idx + 1 :]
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


def is_placeholder_address(address: str) -> bool:
    """Проверить, что адрес пустой или является служебной заглушкой справочника.

    Args:
        address: Значение адреса из справочника или карточки.

    Returns:
        bool: True, если в поле нет настоящего адреса.
    """
    normalized = (address or "").strip().strip(".,").lower()
    return not normalized or normalized in _PLACEHOLDER_ADDRESS_VALUES


def resolve_clean_address(
    address: str,
    *,
    full_address: str = "",
    city: str = "",
) -> str:
    """Вернуть настоящий адрес, заменив заглушку вроде «Объект» полным адресом.

    Args:
        address: Краткий адрес из справочника.
        full_address: Полный адрес организации из того же ответа.
        city: Город, который нужно убрать из начала полного адреса.

    Returns:
        str: Очищенный адрес или пустая строка, если реального адреса нет.
    """
    cleaned = (address or "").strip()
    if not is_placeholder_address(cleaned):
        return cleaned[:255]
    full = (full_address or "").strip()
    if not full:
        return ""
    stripped = strip_city_prefix_from_address(full, city).strip()
    if is_placeholder_address(stripped):
        return ""
    return stripped[:255]


def detect_sport_evidence(name: str, categories: list[str]) -> set[str]:
    """Определить, какие виды спорта подтверждаются названием и рубриками организации.

    Args:
        name: Название организации.
        categories: Список рубрик/категорий из справочника.

    Returns:
        set[str]: Подмножество ``{"tennis", "padel"}``.
    """
    haystack = f"{name} {' '.join(categories)}".lower()
    evidence: set[str] = set()
    if any(keyword in haystack for keyword in TENNIS_KEYWORDS):
        evidence.add("tennis")
    if any(keyword in haystack for keyword in PADEL_KEYWORDS):
        evidence.add("padel")
    return evidence


def is_relevant_org(
    name: str,
    categories: list[str],
    *,
    venue_sport: str | None = None,
) -> bool:
    """Отсечь настольный теннис, магазины инвентаря и нерелевантный шум.

    Если передан ``venue_sport``, дополнительно требуется подтверждение профиля
    организации (теннис/падел) в названии или категориях. Это не даёт фитнес-клубам
    и бассейнам без теннисных кортов попадать в выдачу по запросу «теннисный корт».

    Args:
        name: Название организации.
        categories: Рубрики/категории организации.
        venue_sport: Ожидаемый вид спорта: ``tennis``, ``padel`` или ``both``.

    Returns:
        bool: True, если организация подходит под фильтр.
    """
    haystack = f"{name} {' '.join(categories)}".lower()
    if any(bad in haystack for bad in EXCLUDE_KEYWORDS):
        return False
    if venue_sport is None:
        return True
    allowed = _VENUE_SUPPORTED_SPORTS.get(venue_sport)
    if allowed is None:
        return True
    return bool(detect_sport_evidence(name, categories) & set(allowed))


def merge_photo_candidates(
    primary: list[dict[str, object]] | None,
    fallback: list[dict[str, object]] | None,
    *,
    max_selected: int = 5,
    max_total: int = 8,
) -> list[dict[str, object]]:
    """Объединить фото с сайта и резервного источника, сохранив не более 5 выбранных.

    Args:
        primary: Фото, извлечённые с сайта клуба.
        fallback: Резервные фото из карт/справочника.
        max_selected: Сколько фото будет загружено при импорте.
        max_total: Максимальное число кандидатов в списке.

    Returns:
        list[dict[str, object]]: Нормализованный список кандидатов на фото.
    """
    result: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in list(primary or []) + list(fallback or []):
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url or url in seen:
            continue
        if len(result) >= max_total:
            break
        seen.add(url)
        result.append(
            {
                "url": url,
                "alt": str(item.get("alt") or "").strip()[:120],
                "selected": bool(item.get("selected", True)),
                "is_main": bool(item.get("is_main", False)),
            }
        )

    selected_count = 0
    main_chosen = False
    for item in result:
        if item.get("is_main") and not main_chosen and selected_count < max_selected:
            item["selected"] = True
            item["is_main"] = True
            main_chosen = True
            selected_count += 1
            continue
        item["is_main"] = False
        if item.get("selected") and selected_count < max_selected:
            selected_count += 1
        else:
            item["selected"] = False

    if not main_chosen and result:
        chosen = next((item for item in result if item.get("selected")), None)
        if chosen is None:
            chosen = result[0]
            chosen["selected"] = True
        chosen["is_main"] = True
    return result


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
