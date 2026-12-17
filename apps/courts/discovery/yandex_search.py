"""Поиск теннисных и падел-клубов через Yandex Search API (Поиск по организациям)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import requests
from django.conf import settings
from loguru import logger

from apps.courts.geocoder import REQUEST_HEADERS, _request_yandex

YANDEX_ORG_SEARCH_URL = "https://search-maps.yandex.ru/v1/"
DEFAULT_TIMEOUT = 15

# Запросы к Яндекс Поиску по организациям в зависимости от вида спорта.
_SPORT_QUERIES: dict[str, tuple[str, ...]] = {
    "tennis": ("теннисный корт", "теннисный клуб"),
    "padel": ("падел корт", "падел клуб"),
    "both": ("теннисный корт", "теннисный клуб", "падел корт"),
}

# Ключевые слова для отсева нерелевантных организаций (напр. настольный теннис, магазины).
_EXCLUDE_KEYWORDS = (
    "настольн",
    "пинг-понг",
    "ping-pong",
    "ping pong",
    "магазин",
    "ремонт ракеток",
    "стрингер",
)


class YandexOrgSearchError(RuntimeError):
    """Ошибка запроса к Yandex Search API (Поиск по организациям)."""


@dataclass(slots=True)
class DiscoveredOrg:
    """Сырая организация, найденная в Яндекс Поиске по организациям."""

    external_id: str
    name: str
    city: str
    address: str
    full_address: str = ""
    latitude: float | None = None
    longitude: float | None = None
    phone: str = ""
    website: str = ""
    working_hours: str = ""
    categories: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


def get_yandex_search_api_key() -> str:
    """Вернуть API-ключ для Поиска по организациям (отдельный или общий с картами)."""
    return str(
        getattr(settings, "YANDEX_SEARCH_API_KEY", "")
        or getattr(settings, "YANDEX_GEOCODER_API_KEY", "")
        or getattr(settings, "YANDEX_MAPS_API_KEY", "")
        or ""
    ).strip()


def _get_city_bbox(
    city: str,
    *,
    api_key: str,
    referer: str | None = None,
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    """Определить центр (lon, lat) и размер окна (spn_lon, spn_lat) города через Geocoder."""
    members = _request_yandex(
        f"{city}, Россия",
        api_key=api_key,
        lang="ru_RU",
        referer=referer,
        results=3,
        kind="locality",
    )
    if not members:
        members = _request_yandex(
            f"{city}, Россия",
            api_key=api_key,
            lang="ru_RU",
            referer=referer,
            results=3,
        )
    if not members:
        return None

    geo = members[0].get("GeoObject") or {}
    pos = (geo.get("Point") or {}).get("pos", "")
    parts = str(pos).split()
    if len(parts) != 2:
        return None
    try:
        lon, lat = float(parts[0]), float(parts[1])
    except ValueError:
        return None

    env = (geo.get("boundedBy") or {}).get("Envelope") or {}
    lower = str(env.get("lowerCorner") or "").split()
    upper = str(env.get("upperCorner") or "").split()
    if len(lower) == 2 and len(upper) == 2:
        try:
            spn_lon = max(0.15, min(1.5, abs(float(upper[0]) - float(lower[0]))))
            spn_lat = max(0.15, min(1.5, abs(float(upper[1]) - float(lower[1]))))
            return (lon, lat), (spn_lon, spn_lat)
        except ValueError:
            pass
    return (lon, lat), (0.35, 0.35)


def _strip_city_prefix_from_address(full_address: str, city: str) -> str:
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


def _is_relevant_org(name: str, categories: list[str]) -> bool:
    """Отсечь настольный теннис, магазины инвентаря и прочий шум."""
    haystack = f"{name} {' '.join(categories)}".lower()
    return not any(bad in haystack for bad in _EXCLUDE_KEYWORDS)


def _parse_feature(
    feature: dict[str, Any], *, default_city: str
) -> DiscoveredOrg | None:
    """Разобрать один GeoJSON Feature из ответа search-maps.yandex.ru/v1/."""
    props = feature.get("properties") or {}
    meta = props.get("CompanyMetaData") or {}
    name = str(meta.get("name") or props.get("name") or "").strip()
    if not name:
        return None

    categories = [
        str(cat.get("name") or "").strip()
        for cat in (meta.get("Categories") or [])
        if isinstance(cat, dict) and cat.get("name")
    ]
    if not _is_relevant_org(name, categories):
        return None

    full_address = str(meta.get("address") or props.get("description") or "").strip()
    address = _strip_city_prefix_from_address(full_address, default_city)

    lon: float | None = None
    lat: float | None = None
    geom = feature.get("geometry") or {}
    coords = geom.get("coordinates")
    if isinstance(coords, (list, tuple)) and len(coords) >= 2:
        try:
            lon = round(float(coords[0]), 6)
            lat = round(float(coords[1]), 6)
        except (TypeError, ValueError):
            lon, lat = None, None

    phone = ""
    for ph in meta.get("Phones") or []:
        if isinstance(ph, dict) and ph.get("formatted"):
            phone = str(ph["formatted"]).strip()[:50]
            break

    website = str(meta.get("url") or "").strip()
    if website and "://" not in website:
        website = f"https://{website}"

    hours_obj = meta.get("Hours") or {}
    working_hours = str(hours_obj.get("text") or "").strip()[:255]

    external_id = str(meta.get("id") or "").strip()
    if not external_id:
        external_id = f"{name.lower()}|{address.lower()}"[:120]

    return DiscoveredOrg(
        external_id=external_id,
        name=name[:200],
        city=default_city.strip()[:100],
        address=address[:255],
        full_address=full_address,
        latitude=lat,
        longitude=lon,
        phone=phone,
        website=website[:500],
        working_hours=working_hours,
        categories=categories,
        raw={
            "id": external_id,
            "categories": categories,
            "full_address": full_address,
        },
    )


def search_organizations_yandex(
    *,
    city: str,
    venue_sport: str = "tennis",
    max_results: int = 30,
    api_key: str | None = None,
    referer: str | None = None,
) -> list[DiscoveredOrg]:
    """Найти теннисные/падел-клубы в городе через Yandex Search API."""
    resolved_key = (api_key or get_yandex_search_api_key()).strip()
    if not resolved_key:
        raise YandexOrgSearchError(
            "Не задан API-ключ Яндекса (YANDEX_SEARCH_API_KEY / YANDEX_GEOCODER_API_KEY)."
        )

    clean_city = (city or "").strip()
    if not clean_city:
        raise YandexOrgSearchError("Укажите город для поиска.")

    resolved_referer = (
        referer
        if referer is not None
        else str(getattr(settings, "YANDEX_GEOCODER_REFERER", "") or "")
    ).strip() or None

    bbox = _get_city_bbox(
        clean_city,
        api_key=resolved_key,
        referer=resolved_referer,
    )
    queries = _SPORT_QUERIES.get(venue_sport, _SPORT_QUERIES["tennis"])
    limit = max(1, min(int(max_results), 100))

    headers = dict(REQUEST_HEADERS)
    if resolved_referer:
        headers["Referer"] = resolved_referer.rstrip("/")

    seen_ids: set[str] = set()
    found: list[DiscoveredOrg] = []

    for query in queries:
        if len(found) >= limit:
            break
        skip = 0
        per_page = min(50, limit)
        while len(found) < limit and skip < 100:
            params: dict[str, str | int] = {
                "apikey": resolved_key,
                "text": f"{query} {clean_city}",
                "type": "biz",
                "lang": "ru_RU",
                "results": per_page,
                "skip": skip,
            }
            if bbox is not None:
                (lon, lat), (spn_lon, spn_lat) = bbox
                params["ll"] = f"{lon},{lat}"
                params["spn"] = f"{spn_lon},{spn_lat}"
                params["rspn"] = 1

            try:
                resp = requests.get(
                    YANDEX_ORG_SEARCH_URL,
                    params=params,
                    headers=headers,
                    timeout=DEFAULT_TIMEOUT,
                )
            except requests.RequestException as exc:
                raise YandexOrgSearchError(
                    f"Сетевая ошибка Yandex Search API: {exc}"
                ) from exc

            if resp.status_code != 200:
                detail = resp.text[:300]
                raise YandexOrgSearchError(
                    f"Yandex Search API вернул HTTP {resp.status_code}: {detail}"
                )

            try:
                data = resp.json()
            except ValueError as exc:
                raise YandexOrgSearchError(
                    "Yandex Search API вернул невалидный JSON."
                ) from exc

            features = data.get("features") or []
            if not features:
                break

            for feature in features:
                if len(found) >= limit:
                    break
                org = _parse_feature(feature, default_city=clean_city)
                if org is None:
                    continue
                if org.external_id in seen_ids:
                    continue
                seen_ids.add(org.external_id)
                found.append(org)

            if len(features) < per_page:
                break
            skip += per_page

    logger.info(
        "Yandex Org Search: город={} спорт={} найдено={}",
        clean_city,
        venue_sport,
        len(found),
    )
    return found
