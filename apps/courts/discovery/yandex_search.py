"""Поиск теннисных и падел-клубов через Yandex Search API (Поиск по организациям)."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

import requests
from django.conf import settings
from loguru import logger

from apps.courts.geocoder import REQUEST_HEADERS, _request_yandex

from .base import (
    DISCOVERY_MAX_START_PAGE,
    DISCOVERY_PAGE_SIZE,
    OrgSearchError,
    OrgSearchStats,
    normalize_website_url,
    resolve_clean_address,
)
from .base import (
    SPORT_QUERIES as _SPORT_QUERIES,
)
from .base import (
    DiscoveredOrg as DiscoveredOrg,
)
from .base import (
    is_relevant_org as _is_relevant_org,
)
from .base import (
    strip_city_prefix_from_address as _strip_city_prefix_from_address,
)

YANDEX_ORG_SEARCH_URL = "https://search-maps.yandex.ru/v1/"
DEFAULT_TIMEOUT = 15
YANDEX_PAGE_STEP = DISCOVERY_PAGE_SIZE
YANDEX_MAX_RESULTS_PER_REQUEST = 50
YANDEX_MAX_PAGE = DISCOVERY_MAX_START_PAGE
YANDEX_MAX_SKIP = YANDEX_MAX_PAGE * YANDEX_PAGE_STEP


class YandexOrgSearchError(OrgSearchError):
    """Ошибка запроса к Yandex Search API (Поиск по организациям)."""


def get_yandex_search_api_key() -> str:
    """Вернуть API-ключ для «API Поиска по организациям» (``YANDEX_SEARCH_API_KEY``).

    Ключи Геокодера и JS API Карт (``YANDEX_GEOCODER_API_KEY``, ``YANDEX_MAPS_API_KEY``)
    не принимаются endpoint-ом ``search-maps.yandex.ru/v1/`` (Яндекс возвращает HTTP 403
    ``Invalid key``), поэтому fallback на них намеренно не используется.
    """
    return str(getattr(settings, "YANDEX_SEARCH_API_KEY", "") or "").strip()


def _get_yandex_geocoder_api_key() -> str:
    """Вернуть API-ключ Яндекс Геокодера для определения границ города."""
    return str(
        getattr(settings, "YANDEX_GEOCODER_API_KEY", "")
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


def _parse_feature(
    feature: dict[str, Any],
    *,
    default_city: str,
    venue_sport: str = "tennis",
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
    if not _is_relevant_org(name, categories, venue_sport=venue_sport):
        return None

    full_address = str(meta.get("address") or props.get("description") or "").strip()
    raw_address = (
        _strip_city_prefix_from_address(full_address, default_city)
        if full_address
        else ""
    )
    address = resolve_clean_address(
        raw_address,
        full_address=full_address,
        city=default_city,
    )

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

    website = normalize_website_url(str(meta.get("url") or ""))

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
        website=website,
        working_hours=working_hours,
        categories=categories,
        raw={
            "id": external_id,
            "source": "yandex_search",
            "categories": categories,
            "full_address": full_address,
        },
        external_source="yandex_search",
    )


def search_organizations_yandex(
    *,
    city: str,
    venue_sport: str = "tennis",
    max_results: int = 30,
    start_page: int = 1,
    skip_predicate: Callable[[DiscoveredOrg], bool] | None = None,
    stats: OrgSearchStats | None = None,
    api_key: str | None = None,
    geocoder_api_key: str | None = None,
    referer: str | None = None,
) -> list[DiscoveredOrg]:
    """Найти теннисные/падел-клубы в городе через Yandex Search API.

    Args:
        city: Город поиска.
        venue_sport: Вид спорта (``tennis``, ``padel``, ``both``).
        max_results: Максимум новых организаций за запуск (1..100).
        start_page: Стартовая логическая страница (1-based, 1 стр. = 10 орг.).
        skip_predicate: Опциональный фильтр — если возвращает True, организация
            пропускается и не засчитывается в ``max_results``.
        stats: Опциональный контейнер для возврата метаданных пагинации и пропусков.
        api_key: Явный ключ API Поиска по организациям.
        geocoder_api_key: Явный ключ Геокодера для bbox города.
        referer: HTTP Referer для ключей с ограничением по домену.

    Returns:
        list[DiscoveredOrg]: Найденные (и не пропущенные) организации.
    """
    resolved_key = (
        api_key if api_key is not None else get_yandex_search_api_key()
    ).strip()
    if not resolved_key:
        raise YandexOrgSearchError(
            "Не задан API-ключ Яндекс Поиска по организациям (переменная окружения "
            "YANDEX_SEARCH_API_KEY). Ключи Геокодера и JS API Карт "
            "(YANDEX_GEOCODER_API_KEY / YANDEX_MAPS_API_KEY) не подходят для "
            "search-maps.yandex.ru. Задайте YANDEX_SEARCH_API_KEY или переключите "
            "источник поиска на «2ГИС (Places API)»."
        )

    clean_city = (city or "").strip()
    if not clean_city:
        raise YandexOrgSearchError("Укажите город для поиска.")

    resolved_referer = (
        referer
        if referer is not None
        else str(getattr(settings, "YANDEX_GEOCODER_REFERER", "") or "")
    ).strip() or None

    resolved_geocoder_key = (
        geocoder_api_key
        if geocoder_api_key is not None
        else _get_yandex_geocoder_api_key()
    ).strip()
    bbox = (
        _get_city_bbox(
            clean_city,
            api_key=resolved_geocoder_key,
            referer=resolved_referer,
        )
        if resolved_geocoder_key
        else None
    )
    queries = _SPORT_QUERIES.get(venue_sport, _SPORT_QUERIES["tennis"])
    limit = max(1, min(int(max_results), 100))
    first_page = max(1, min(int(start_page), YANDEX_MAX_PAGE))
    start_skip = (first_page - 1) * YANDEX_PAGE_STEP
    max_scan_items = (
        min(250, max(100, limit * 3)) if skip_predicate is not None else max(100, limit)
    )
    max_skip = min(YANDEX_MAX_SKIP, start_skip + max_scan_items)

    search_stats = stats if stats is not None else OrgSearchStats()
    search_stats.start_page = first_page
    search_stats.last_page = 0
    search_stats.next_page = None
    search_stats.pages_fetched = 0
    search_stats.has_more = False
    search_stats.api_total = None
    search_stats.skipped_existing = 0
    search_stats.hit_page_limit = False
    search_stats.note = ""

    headers = dict(REQUEST_HEADERS)
    if resolved_referer:
        headers["Referer"] = resolved_referer.rstrip("/")

    seen_ids: set[str] = set()
    found: list[DiscoveredOrg] = []

    for query in queries:
        if len(found) >= limit:
            break
        skip = start_skip
        per_page = (
            YANDEX_MAX_RESULTS_PER_REQUEST
            if skip_predicate is not None
            else min(YANDEX_MAX_RESULTS_PER_REQUEST, limit)
        )
        query_has_more = False
        query_next_page: int | None = None
        query_total_recorded = False

        while len(found) < limit and skip < max_skip:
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
                if resp.status_code == 403:
                    raise YandexOrgSearchError(
                        "Yandex Search API вернул HTTP 403 (ключ отклонён): убедитесь, "
                        "что в YANDEX_SEARCH_API_KEY указан ключ именно от сервиса "
                        "«API Поиска по организациям» (не от Геокодера и не от JS API Карт), "
                        "и что тариф/лимиты активны. Либо выберите источник «2ГИС (Places API)». "
                        f"Ответ: {detail}"
                    )
                raise YandexOrgSearchError(
                    f"Yandex Search API вернул HTTP {resp.status_code}: {detail}"
                )

            try:
                data = resp.json()
            except ValueError as exc:
                raise YandexOrgSearchError(
                    "Yandex Search API вернул невалидный JSON."
                ) from exc

            search_stats.pages_fetched += 1
            resp_meta = (
                data.get("properties", {})
                .get("ResponseMetaData", {})
                .get("SearchResponse", {})
            )
            raw_found = resp_meta.get("found") if isinstance(resp_meta, dict) else None
            if (
                isinstance(raw_found, int)
                and raw_found > 0
                and not query_total_recorded
            ):
                search_stats.api_total = max(search_stats.api_total or 0, raw_found)
                query_total_recorded = True

            features = data.get("features") or []
            if not features:
                query_has_more = False
                query_next_page = None
                break

            consumed_in_batch = 0
            batch_fully_consumed = True
            for feature in features:
                if len(found) >= limit:
                    batch_fully_consumed = False
                    break
                consumed_in_batch += 1
                org = _parse_feature(
                    feature,
                    default_city=clean_city,
                    venue_sport=venue_sport,
                )
                if org is None:
                    continue
                if org.external_id in seen_ids:
                    continue
                seen_ids.add(org.external_id)
                if skip_predicate is not None and skip_predicate(org):
                    search_stats.skipped_existing += 1
                    continue
                found.append(org)

            next_offset = skip + consumed_in_batch
            if consumed_in_batch > 0:
                touched_last_page = max(
                    first_page, math.ceil(next_offset / YANDEX_PAGE_STEP)
                )
                search_stats.last_page = max(search_stats.last_page, touched_last_page)

            if not batch_fully_consumed:
                next_logical_page = (next_offset // YANDEX_PAGE_STEP) + 1
                if next_logical_page <= YANDEX_MAX_PAGE:
                    query_has_more = True
                    query_next_page = next_logical_page
                else:
                    search_stats.hit_page_limit = True
                    query_has_more = False
                    query_next_page = None
                break

            reached_end = len(features) < per_page or (
                isinstance(raw_found, int)
                and raw_found > 0
                and skip + len(features) >= raw_found
            )
            if reached_end:
                query_has_more = False
                query_next_page = None
                break

            skip += len(features)
            next_logical_page = (skip // YANDEX_PAGE_STEP) + 1
            if next_logical_page > YANDEX_MAX_PAGE:
                search_stats.hit_page_limit = True
                query_has_more = False
                query_next_page = None
                break
            query_has_more = True
            query_next_page = next_logical_page

        if query_has_more and query_next_page is not None:
            search_stats.has_more = True
            if (
                search_stats.next_page is None
                or query_next_page < search_stats.next_page
            ):
                search_stats.next_page = query_next_page

    if not search_stats.note:
        if search_stats.hit_page_limit:
            search_stats.note = (
                f"Достигнут максимальный предел пагинации ({YANDEX_MAX_PAGE} страниц)."
            )
        elif search_stats.has_more and search_stats.next_page is not None:
            if search_stats.api_total:
                approx_pages = math.ceil(search_stats.api_total / YANDEX_PAGE_STEP)
                search_stats.note = (
                    f"Всего в источнике ~{search_stats.api_total} "
                    f"(≈{approx_pages} стр.). Следующая страница: {search_stats.next_page}."
                )
            else:
                search_stats.note = (
                    f"В источнике остались результаты — можно продолжить со стр. "
                    f"{search_stats.next_page}."
                )
        elif search_stats.pages_fetched > 0:
            search_stats.note = (
                "Выдача источника по этому запросу просмотрена до конца."
            )
        elif first_page > 1:
            search_stats.note = (
                f"Начиная со стр. {first_page} источник не вернул организаций — "
                "возможно, выдача закончилась раньше."
            )

    logger.info(
        "Yandex Org Search: город={} спорт={} стр={}..{} "
        "найдено={} пропущено={} след_стр={}",
        clean_city,
        venue_sport,
        first_page,
        search_stats.last_page or first_page,
        len(found),
        search_stats.skipped_existing,
        search_stats.next_page or "-",
    )
    return found
