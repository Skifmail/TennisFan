"""Резервное обогащение карточки клуба контактами и фото с публичных Яндекс Карт.

2ГИС Places API может не возвращать ``contact_groups`` без отдельного разрешения
(тогда теряются сайт, телефон и WhatsApp). Модуль ищет ту же организацию на
публичной странице Яндекс Карт, строго сверяя название, адрес и координаты, и
извлекает официальный сайт, телефон, WhatsApp, фото и часы работы.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests
from loguru import logger

from apps.core.geo import normalize_geo_text
from apps.courts.schedule.providers.base import BROWSER_USER_AGENT

from .base import normalize_website_url, normalize_whatsapp_contact

YANDEX_MAPS_URL = "https://yandex.ru/maps/"
YANDEX_MAPS_TIMEOUT = 15

# Сколько фото берём из карточки Яндекс Карт (первые 5 выбранных загрузит импорт).
MAX_YANDEX_PHOTOS = 8
YANDEX_PHOTO_SIZE = "XL"

_PHOTO_TEMPLATE_TOKEN = "%s"
_STATE_VIEW_RE = re.compile(
    r'<script[^>]*class="[^"]*\bstate-view\b[^"]*"[^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)
_WORD_RE = re.compile(r"[a-zа-я0-9]+", re.IGNORECASE)

_SOCIAL_HOSTS: tuple[str, ...] = (
    "vk.com",
    "t.me",
    "telegram.me",
    "instagram.com",
    "ok.ru",
    "youtube.com",
    "youtu.be",
    "dzen.ru",
    "facebook.com",
    "wa.me",
    "api.whatsapp.com",
)
_SKIP_WEBSITE_HOSTS: tuple[str, ...] = (
    "yandex.ru",
    "yandex.com",
    "yandex.by",
    "ya.ru",
)
_TRACKING_PREFIXES: tuple[str, ...] = ("utm_",)
_TRACKING_PARAMS: frozenset[str] = frozenset(
    {
        "yclid",
        "ysclid",
        "gclid",
        "fbclid",
        "etext",
        "from",
        "ref",
        "source",
    }
)

# Слова, которые не помогают отличить один клуб от другого.
_GENERIC_NAME_WORDS: frozenset[str] = frozenset(
    {
        "клуб",
        "теннисный",
        "теннис",
        "тенниса",
        "теннисные",
        "корт",
        "корты",
        "кортов",
        "падел",
        "падела",
        "корта",
        "спорт",
        "спортивный",
        "спортивного",
        "комплекс",
        "студия",
        "школа",
        "центр",
        "фитнес",
        "фитнесс",
        "и",
        "в",
        "на",
        "для",
        "по",
        "с",
        "the",
        "club",
        "tennis",
        "padel",
        "fitness",
        "studio",
        "center",
        "school",
        "sports",
        "sport",
    }
)

# Служебные слова адресов, которые не считаются совпадением улицы/дома.
_ADDRESS_STOPWORDS: frozenset[str] = frozenset(
    {
        "россия",
        "russia",
        "край",
        "область",
        "республика",
        "город",
        "г",
        "улица",
        "ул",
        "проспект",
        "просп",
        "переулок",
        "пер",
        "бульвар",
        "б-р",
        "шоссе",
        "ш",
        "микрорайон",
        "мкр",
        "район",
        "р-н",
        "набережная",
        "наб",
        "площадь",
        "пл",
        "корпус",
        "корп",
        "к",
        "строение",
        "стр",
        "дом",
        "д",
    }
)

_MIN_MATCH_SCORE = 75.0
_MAX_MATCH_DISTANCE_METERS = 250.0


@dataclass(slots=True)
class YandexMapsPlace:
    """Данные организации, извлечённые с публичной страницы Яндекс Карт."""

    website: str = ""
    phone: str = ""
    whatsapp: str = ""
    working_hours: str = ""
    categories: list[str] = field(default_factory=list)
    photo_candidates: list[dict[str, object]] = field(default_factory=list)
    matched_name: str = ""
    matched_address: str = ""
    latitude: float | None = None
    longitude: float | None = None


def _words(text: str) -> list[str]:
    """Разбить строку на слова из букв/цифр в нижнем регистре (ё → е)."""
    normalized = normalize_geo_text(text or "").replace("ё", "е")
    return [word for word in _WORD_RE.findall(normalized) if word]


def _distinctive_name_words(text: str) -> set[str]:
    """Оставить значимые слова названия без общих слов вроде «теннисный клуб»."""
    return {word for word in _words(text) if word not in _GENERIC_NAME_WORDS}


def _name_matches(org_name: str, place: dict[str, Any]) -> bool:
    """Проверить, совпадает ли название организации с названием на Яндекс Картах."""
    org_words = _distinctive_name_words(org_name)
    org_norm = " ".join(_words(org_name))
    for key in ("title", "shortTitle"):
        raw = str(place.get(key) or "").strip()
        if not raw:
            continue
        cand_norm = " ".join(_words(raw))
        if org_norm and cand_norm and (org_norm in cand_norm or cand_norm in org_norm):
            return True
        cand_words = _distinctive_name_words(raw)
        if not org_words or not cand_words:
            continue
        common = org_words & cand_words
        if not common:
            continue
        smaller, larger = (
            (org_words, cand_words)
            if len(org_words) <= len(cand_words)
            else (cand_words, org_words)
        )
        if smaller.issubset(larger):
            return True
        if len(common) / len(org_words | cand_words) >= 0.5:
            return True
    return False


def _address_tokens(text: str) -> set[str]:
    """Получить значимые токены адреса (улица, дом)."""
    tokens: set[str] = set()
    for word in _words(text):
        if word in _ADDRESS_STOPWORDS:
            continue
        if len(word) < 2:
            continue
        tokens.add(word)
    return tokens


def _address_matches(org_address: str, place_full_address: str) -> bool:
    """Сверить адрес по совпадению улицы и номера дома."""
    if not org_address or not place_full_address:
        return False
    left = _address_tokens(org_address)
    right = _address_tokens(place_full_address)
    common = left & right
    if not common:
        return False
    has_street = any(
        not any(ch.isdigit() for ch in token) and len(token) >= 4 for token in common
    )
    has_number = any(any(ch.isdigit() for ch in token) for token in common)
    return has_street and has_number


def _haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Расстояние между двумя точками в метрах."""
    radius = 6_371_000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    )
    return 2 * radius * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _extract_place_coords(place: dict[str, Any]) -> tuple[float | None, float | None]:
    """Извлечь (lat, lon) из координат Яндекс Карт формата [lon, lat]."""
    raw = place.get("coordinates")
    if not isinstance(raw, (list, tuple)) or len(raw) < 2:
        return None, None
    try:
        lon = float(raw[0])
        lat = float(raw[1])
    except (TypeError, ValueError):
        return None, None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None, None
    return lat, lon


def _richness(place: dict[str, Any]) -> int:
    """Оценка полноты объекта для выбора лучшего дубля из состояния страницы."""
    score = 0
    if place.get("urls"):
        score += 10
    if place.get("phones"):
        score += 10
    if place.get("photos"):
        score += 5
    if place.get("socialLinks"):
        score += 3
    if place.get("workingTimeText"):
        score += 2
    return score


def _collect_place_objects(data: Any) -> list[dict[str, Any]]:
    """Собрать объекты организаций из JSON-состояния страницы Яндекс Карт."""
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if isinstance(node.get("shortTitle"), str) and isinstance(
                node.get("fullAddress"), str
            ):
                key = (
                    node.get("shortTitle"),
                    node.get("fullAddress"),
                    tuple(node.get("coordinates") or []),
                )
                existing = merged.get(key)
                if existing is None:
                    merged[key] = dict(node)
                elif _richness(node) > _richness(existing):
                    for field_name in (
                        "urls",
                        "phones",
                        "photos",
                        "socialLinks",
                        "categories",
                        "workingTimeText",
                        "title",
                    ):
                        if not existing.get(field_name) and node.get(field_name):
                            existing[field_name] = node[field_name]
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    return list(merged.values())


def _extract_state_data(html_text: str) -> list[dict[str, Any]]:
    """Разобрать HTML страницы Яндекс Карт и вернуть объекты организаций."""
    places: list[dict[str, Any]] = []
    for match in _STATE_VIEW_RE.finditer(html_text or ""):
        raw_json = match.group(1).strip()
        if not raw_json:
            continue
        try:
            data = json.loads(raw_json)
        except ValueError:
            continue
        places.extend(_collect_place_objects(data))
    return places


def _clean_website_url(raw: str) -> str:
    """Убрать трекинговые параметры из ссылки на официальный сайт."""
    cleaned = normalize_website_url(raw)
    if not cleaned:
        return ""
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return ""
    host = parts.netloc.lower().removeprefix("www.")
    if any(host == skip or host.endswith(f".{skip}") for skip in _SKIP_WEBSITE_HOSTS):
        return ""
    query_items = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith(_TRACKING_PREFIXES)
        and key.lower() not in _TRACKING_PARAMS
    ]
    return urlunsplit(
        (
            parts.scheme or "https",
            parts.netloc,
            parts.path or "/",
            urlencode(query_items),
            "",
        )
    )[:500]


def _extract_website(place: dict[str, Any]) -> str:
    """Выбрать основной сайт организации (не соцсеть, если есть альтернатива)."""
    urls = place.get("urls")
    if not isinstance(urls, list):
        return ""
    primary = ""
    fallback = ""
    for raw in urls:
        if isinstance(raw, dict):
            raw = raw.get("url") or raw.get("href") or ""
        cleaned = _clean_website_url(str(raw or ""))
        if not cleaned:
            continue
        low = cleaned.lower()
        if any(host in low for host in _SOCIAL_HOSTS):
            if not fallback:
                fallback = cleaned
        elif not primary:
            primary = cleaned
    return primary or fallback


def _extract_phone_and_whatsapp(place: dict[str, Any]) -> tuple[str, str]:
    """Извлечь телефон и WhatsApp из блока ``phones`` и ``socialLinks``."""
    phone = ""
    whatsapp = ""
    raw_phones = place.get("phones")
    if isinstance(raw_phones, list):
        for item in raw_phones:
            if not isinstance(item, dict):
                continue
            ptype = str(item.get("type") or "").strip().lower()
            number = str(item.get("number") or item.get("value") or "").strip()
            if ptype == "whatsapp" and not whatsapp:
                whatsapp = normalize_whatsapp_contact(number)
            elif ptype in ("", "phone") and number and not phone:
                phone = number[:50]

    social = place.get("socialLinks")
    if isinstance(social, list) and not whatsapp:
        for item in social:
            if not isinstance(item, dict):
                continue
            stype = str(item.get("type") or "").strip().lower()
            if stype != "whatsapp":
                continue
            whatsapp = normalize_whatsapp_contact(
                str(item.get("href") or item.get("readableHref") or "")
            )
            if whatsapp:
                break
    return phone, whatsapp


def _extract_categories(place: dict[str, Any]) -> list[str]:
    """Вернуть названия категорий организации с Яндекс Карт."""
    categories: list[str] = []
    for item in place.get("categories") or []:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
        else:
            name = str(item or "").strip()
        if name and name not in categories:
            categories.append(name)
    return categories


def _extract_photos(place: dict[str, Any]) -> list[dict[str, object]]:
    """Преобразовать шаблоны фото Яндекс Карт в список URL-кандидатов."""
    photos_obj = place.get("photos")
    raw_items: list[Any] = []
    if isinstance(photos_obj, dict):
        items = photos_obj.get("items")
        if isinstance(items, list):
            raw_items.extend(items)
        if not raw_items and photos_obj.get("urlTemplate"):
            raw_items.append({"urlTemplate": photos_obj.get("urlTemplate")})
    elif isinstance(photos_obj, list):
        raw_items.extend(photos_obj)

    result: list[dict[str, object]] = []
    seen: set[str] = set()
    for raw in raw_items:
        if len(result) >= MAX_YANDEX_PHOTOS:
            break
        if isinstance(raw, dict):
            template = str(
                raw.get("urlTemplate") or raw.get("url") or raw.get("origUrl") or ""
            ).strip()
            alt = str(raw.get("alt") or "").strip()
        else:
            template = str(raw or "").strip()
            alt = ""
        if not template:
            continue
        url = (
            template.replace(_PHOTO_TEMPLATE_TOKEN, YANDEX_PHOTO_SIZE)
            if _PHOTO_TEMPLATE_TOKEN in template
            else template
        )
        if not url.startswith(("http://", "https://")):
            continue
        if url in seen:
            continue
        seen.add(url)
        idx = len(result)
        result.append(
            {
                "url": url,
                "alt": (alt or f"Фото клуба {idx + 1}")[:120],
                "selected": idx < 5,
                "is_main": idx == 0,
            }
        )
    return result


def _score_place(
    *,
    org_name: str,
    org_address: str,
    org_city: str,
    org_lat: float | None,
    org_lon: float | None,
    venue_sport: str,
    place: dict[str, Any],
) -> float | None:
    """Оценить соответствие объекта Яндекс Карт организации; None — не подходит."""
    place_lat, place_lon = _extract_place_coords(place)
    distance: float | None = None
    if (
        org_lat is not None
        and org_lon is not None
        and place_lat is not None
        and place_lon is not None
    ):
        distance = _haversine_meters(org_lat, org_lon, place_lat, place_lon)
        if distance > _MAX_MATCH_DISTANCE_METERS:
            return None

    name_match = _name_matches(org_name, place)
    full_address = str(place.get("fullAddress") or "")
    address_match = _address_matches(org_address, full_address)

    if distance is not None:
        plausible = distance <= 150.0 and (name_match or address_match)
    else:
        city_low = normalize_geo_text(org_city)
        address_low = normalize_geo_text(full_address)
        plausible = name_match and (
            address_match or (bool(city_low) and city_low in address_low)
        )
    if not plausible:
        return None

    score = 0.0
    if distance is not None:
        score += max(0.0, 100.0 - distance)
        if distance <= 60.0:
            score += 40.0
        elif distance <= 150.0:
            score += 20.0
    if name_match:
        score += 60.0
    if address_match:
        score += 50.0

    if venue_sport:
        categories_haystack = " ".join(_extract_categories(place)).lower()
        if venue_sport in ("tennis", "both") and (
            "теннис" in categories_haystack or "tennis" in categories_haystack
        ):
            score += 30.0
        if venue_sport in ("padel", "both") and (
            "падел" in categories_haystack or "padel" in categories_haystack
        ):
            score += 30.0
    if place.get("urls"):
        score += 5.0
    if place.get("phones"):
        score += 5.0
    return score


def lookup_yandex_maps_place(
    *,
    name: str,
    city: str,
    address: str = "",
    latitude: float | None = None,
    longitude: float | None = None,
    venue_sport: str = "",
    timeout: int = YANDEX_MAPS_TIMEOUT,
) -> YandexMapsPlace | None:
    """Найти организацию на публичных Яндекс Картах и извлечь контакты/фото.

    Ошибки сети и неожиданная разметка не считаются критичными: возвращается
    ``None``, а конвейер продолжает работать без резервных данных.

    Args:
        name: Название организации.
        city: Город.
        address: Улица и дом.
        latitude: Широта из справочника (для ``ll`` и строгой сверки).
        longitude: Долгота из справочника.
        venue_sport: Ожидаемый вид спорта для выбора лучшей ветки организации.
        timeout: Таймаут HTTP-запроса в секундах.

    Returns:
        YandexMapsPlace | None: Найденные данные либо None.
    """
    query_parts = [part.strip() for part in (name, address, city) if part.strip()]
    if not query_parts:
        return None
    query = " ".join(query_parts)[:300]
    params: dict[str, str | int] = {"text": query, "lang": "ru_RU"}
    if latitude is not None and longitude is not None:
        params["ll"] = f"{longitude:.6f},{latitude:.6f}"
        params["z"] = 17
    headers = {
        "User-Agent": BROWSER_USER_AGENT,
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.5",
    }
    try:
        resp = requests.get(
            YANDEX_MAPS_URL,
            params=params,
            headers=headers,
            timeout=timeout,
            allow_redirects=True,
        )
    except requests.RequestException as exc:
        logger.debug("Не удалось получить Яндекс Карты для «{}»: {}", name, exc)
        return None
    if resp.status_code != 200:
        logger.debug("Яндекс Карты вернули HTTP {} для «{}»", resp.status_code, name)
        return None

    try:
        places = _extract_state_data(resp.text)
    except Exception as exc:  # noqa: BLE001 - резервный источник не должен ронять поиск
        logger.debug("Не удалось разобрать Яндекс Карты для «{}»: {}", name, exc)
        return None
    if not places:
        logger.debug("Яндекс Карты: не найдено состояние организации для «{}»", name)
        return None

    scored: list[tuple[float, dict[str, Any]]] = []
    for place in places:
        score = _score_place(
            org_name=name,
            org_address=address,
            org_city=city,
            org_lat=latitude,
            org_lon=longitude,
            venue_sport=venue_sport,
            place=place,
        )
        if score is not None:
            scored.append((score, place))
    if not scored:
        logger.debug("Яндекс Карты: подходящая организация для «{}» не найдена", name)
        return None

    scored.sort(key=lambda pair: pair[0], reverse=True)
    best_score, best_place = scored[0]
    if best_score < _MIN_MATCH_SCORE:
        logger.debug(
            "Яндекс Карты: слишком слабое совпадение ({:.0f}) для «{}»",
            best_score,
            name,
        )
        return None

    phone, whatsapp = _extract_phone_and_whatsapp(best_place)
    lat, lon = _extract_place_coords(best_place)
    working_hours = str(best_place.get("workingTimeText") or "").strip()[:255]
    return YandexMapsPlace(
        website=_extract_website(best_place),
        phone=phone,
        whatsapp=whatsapp,
        working_hours=working_hours,
        categories=_extract_categories(best_place),
        photo_candidates=_extract_photos(best_place),
        matched_name=str(best_place.get("shortTitle") or "")[:200],
        matched_address=str(best_place.get("fullAddress") or "")[:255],
        latitude=lat,
        longitude=lon,
    )
