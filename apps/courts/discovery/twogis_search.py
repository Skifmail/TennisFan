"""Поиск теннисных и падел-клубов через 2ГИС Places API (Catalog 3.0)."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from typing import Any

import requests
from django.conf import settings
from loguru import logger

from apps.core.geo import normalize_geo_text
from apps.courts.geocoder import REQUEST_HEADERS

from .base import (
    DISCOVERY_MAX_START_PAGE,
    DISCOVERY_PAGE_SIZE,
    SPORT_QUERIES,
    DiscoveredOrg,
    OrgSearchError,
    OrgSearchStats,
    is_relevant_org,
    normalize_website_url,
    normalize_whatsapp_contact,
    resolve_clean_address,
    strip_city_prefix_from_address,
)

TWOGIS_ITEMS_URL = "https://catalog.api.2gis.com/3.0/items"
DEFAULT_TIMEOUT = 15

# Рубрики 2ГИС для точного поиска по виду спорта (теннисные и падел-корты).
# Поиск по рубрике в городе даёт только профильные организации, без фитнес-клубов
# и бассейнов, которые 2ГИС возвращает на свободный текстовый запрос.
TWOGIS_SPORT_RUBRICS: dict[str, tuple[str, ...]] = {
    "tennis": ("51241",),
    "padel": ("113419",),
    "both": ("51241", "113419"),
}

# Для демо-ключа 2ГИС максимальный page_size = 10 и максимальный page = 5;
# значение 10 корректно работает и для демо-ключей, и для коммерческих подписок.
TWOGIS_PAGE_SIZE = DISCOVERY_PAGE_SIZE
TWOGIS_DEMO_MAX_PAGE = 5
TWOGIS_MAX_PAGE = DISCOVERY_MAX_START_PAGE

# Запрашиваемые дополнительные поля 2ГИС Places API 3.0.
# Поля без дополнительного разрешения (например, contact_groups на демо-ключе)
# 2ГИС просто опускает в ответе без ошибки.
_TWOGIS_FIELDS = (
    "items.point,"
    "items.full_address_name,"
    "items.address,"
    "items.adm_div,"
    "items.rubrics,"
    "items.schedule,"
    "items.contact_groups,"
    "items.name_ex,"
    "items.org"
)

_WEEKDAY_ORDER: tuple[tuple[str, str], ...] = (
    ("Mon", "Пн"),
    ("Tue", "Вт"),
    ("Wed", "Ср"),
    ("Thu", "Чт"),
    ("Fri", "Пт"),
    ("Sat", "Сб"),
    ("Sun", "Вс"),
)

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

# Префиксы сельских и прочих малых населённых пунктов, для которых adm_div.city не применяется.
_NON_CITY_PREFIXES: tuple[str, ...] = (
    "п. ",
    "пос. ",
    "посёлок ",
    "поселок ",
    "с. ",
    "село ",
    "д. ",
    "дер. ",
    "деревня ",
    "пгт ",
    "пгт. ",
    "ст. ",
    "станица ",
    "х. ",
    "хутор ",
)

_CENTROID_POINT_RE = re.compile(
    r"POINT\s*\(\s*([-+]?\d+(?:\.\d+)?)\s+([-+]?\d+(?:\.\d+)?)\s*\)",
    re.IGNORECASE,
)

# Кеш city_id 2ГИС в рамках процесса, чтобы экономить квоту запросов.
_CITY_ID_CACHE: dict[str, str | None] = {}


class TwoGisSearchError(OrgSearchError):
    """Ошибка запроса к 2ГИС Places API."""


def get_twogis_api_key() -> str:
    """Вернуть API-ключ 2ГИС Places API из переменной окружения ``TWOGIS_API_KEY``."""
    return str(getattr(settings, "TWOGIS_API_KEY", "") or "").strip()


def clear_city_id_cache() -> None:
    """Очистить кеш city_id 2ГИС (удобно для тестов)."""
    _CITY_ID_CACHE.clear()


def _norm_city_name(name: str) -> str:
    """Нормализовать название города для сравнения (регистр, дефисы, ё→е)."""
    return normalize_geo_text(name).replace("ё", "е")


def _extract_meta_error(data: dict[str, Any]) -> tuple[int, str]:
    """Извлечь (meta.code, описание ошибки) из ответа 2ГИС API."""
    meta = data.get("meta") if isinstance(data, dict) else None
    if not isinstance(meta, dict):
        return 200, ""
    raw_code = meta.get("code", 200)
    try:
        code = int(raw_code)
    except (TypeError, ValueError):
        code = 200
    err = meta.get("error")
    if isinstance(err, dict):
        err_type = str(err.get("type") or "").strip()
        err_msg = str(err.get("message") or "").strip()
        detail = (
            f"{err_type}: {err_msg}" if err_type and err_msg else (err_msg or err_type)
        )
    else:
        detail = str(err or "").strip()
    return code, detail


def _request_twogis_items(
    params: dict[str, str | int],
) -> tuple[int, str, list[dict[str, Any]], int]:
    """Выполнить GET-запрос к 2ГИС ``/3.0/items`` и разобрать ``meta`` и ``result``.

    Returns:
        tuple[int, str, list[dict[str, Any]], int]:
            (код_ответа, текст_ошибки, items, total).
    """
    try:
        resp = requests.get(
            TWOGIS_ITEMS_URL,
            params=params,
            headers=dict(REQUEST_HEADERS),
            timeout=DEFAULT_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise TwoGisSearchError(f"Сетевая ошибка 2ГИС Places API: {exc}") from exc

    if resp.status_code != 200:
        detail = resp.text[:300]
        if resp.status_code in (400, 403, 404):
            try:
                err_data = resp.json()
            except ValueError:
                err_data = None
            if isinstance(err_data, dict):
                meta_code, meta_detail = _extract_meta_error(err_data)
                return (
                    meta_code if meta_code != 200 else resp.status_code,
                    meta_detail or detail,
                    [],
                    0,
                )
            return resp.status_code, detail, [], 0
        raise TwoGisSearchError(
            f"2ГИС Places API вернул HTTP {resp.status_code}: {detail}"
        )

    try:
        data = resp.json()
    except ValueError as exc:
        raise TwoGisSearchError("2ГИС Places API вернул невалидный JSON.") from exc

    code, detail = _extract_meta_error(data)
    result = data.get("result") if isinstance(data, dict) else None
    if not isinstance(result, dict):
        return code, detail, [], 0

    raw_items = result.get("items") or []
    items = [item for item in raw_items if isinstance(item, dict)]
    try:
        total = int(result.get("total") or 0)
    except (TypeError, ValueError):
        total = len(items)
    return code, detail, items, total


def _resolve_city_id(city: str, *, api_key: str) -> str | None:
    """Найти ``city_id`` в 2ГИС по названию города для точного геоограничения."""
    clean = (city or "").strip()
    if not clean:
        return None
    low = clean.lower()
    if any(low.startswith(prefix) for prefix in _NON_CITY_PREFIXES):
        return None

    lookup_name = re.sub(r"^(?:г\.|город)\s+", "", clean, flags=re.IGNORECASE).strip()
    cache_key = _norm_city_name(lookup_name)
    if cache_key in _CITY_ID_CACHE:
        return _CITY_ID_CACHE[cache_key]

    code, detail, items, _ = _request_twogis_items(
        {
            "key": api_key,
            "q": lookup_name,
            "type": "adm_div.city",
            "locale": "ru_RU",
            "page_size": 5,
        }
    )
    if code == 403:
        raise TwoGisSearchError(
            "2ГИС Places API вернул 403 (доступ запрещён): проверьте TWOGIS_API_KEY, "
            "активность демо-ключа или подписки и лимиты в platform.2gis.ru. "
            f"Ответ: {detail}"
        )
    if code != 200 or not items:
        _CITY_ID_CACHE[cache_key] = None
        return None

    target_norm = _norm_city_name(lookup_name)
    for item in items:
        item_name = str(item.get("name") or "").strip()
        if item_name and _norm_city_name(item_name) == target_norm:
            city_id = str(item.get("id") or "").strip() or None
            _CITY_ID_CACHE[cache_key] = city_id
            return city_id

    _CITY_ID_CACHE[cache_key] = None
    return None


def _format_twogis_schedule(schedule: Any) -> str:
    """Преобразовать расписание 2ГИС ``schedule`` в читаемую строку на русском."""
    if not isinstance(schedule, dict) or not schedule:
        return ""
    if schedule.get("is_24x7"):
        return "круглосуточно"

    day_entries: list[tuple[str, str]] = []
    for api_day, ru_day in _WEEKDAY_ORDER:
        day_obj = schedule.get(api_day)
        if not isinstance(day_obj, dict):
            continue
        hours_list = day_obj.get("working_hours") or []
        intervals: list[str] = []
        for slot in hours_list:
            if not isinstance(slot, dict):
                continue
            start = str(slot.get("from") or "").strip()
            end = str(slot.get("to") or "").strip()
            if start and end:
                intervals.append(f"{start}–{end}")
        if intervals:
            day_entries.append((ru_day, ", ".join(intervals)))

    if not day_entries:
        comment = str(schedule.get("comment") or "").strip()
        return comment[:255]

    if len(day_entries) == 7 and len({hours for _, hours in day_entries}) == 1:
        return f"ежедневно, {day_entries[0][1]}"[:255]

    # Группируем идущие подряд дни с одинаковым графиком: Пн–Пт 07:00–23:00, Сб–Вс 08:00–22:00.
    groups: list[tuple[str, str, str]] = []
    for ru_day, hours in day_entries:
        if groups and groups[-1][2] == hours:
            start_day, _, prev_hours = groups[-1]
            groups[-1] = (start_day, ru_day, prev_hours)
        else:
            groups.append((ru_day, ru_day, hours))

    parts: list[str] = []
    for start_day, end_day, hours in groups:
        day_label = start_day if start_day == end_day else f"{start_day}–{end_day}"
        parts.append(f"{day_label} {hours}")
    return ", ".join(parts)[:255]


def _extract_contacts(contact_groups: Any) -> tuple[str, str, str]:
    """Извлечь ``(phone, website, whatsapp)`` из массива ``contact_groups`` 2ГИС."""
    if not isinstance(contact_groups, list):
        return "", "", ""

    phone = ""
    whatsapp = ""
    primary_website = ""
    fallback_website = ""

    for group in contact_groups:
        if not isinstance(group, dict):
            continue
        for contact in group.get("contacts") or []:
            if not isinstance(contact, dict):
                continue
            ctype = str(contact.get("type") or "").strip().lower()
            text = str(contact.get("text") or "").strip()
            value = str(contact.get("value") or "").strip()
            url = str(contact.get("url") or "").strip()

            if ctype == "phone" and not phone:
                phone = (text or value)[:50]
            elif ctype == "whatsapp" and not whatsapp:
                whatsapp = normalize_whatsapp_contact(value or url or text)
            elif ctype == "website":
                candidate_url = normalize_website_url(url or value or text)
                if not candidate_url:
                    continue
                low_url = candidate_url.lower()
                if any(host in low_url for host in _SOCIAL_HOSTS):
                    if not fallback_website:
                        fallback_website = candidate_url
                elif not primary_website:
                    primary_website = candidate_url

    return phone, (primary_website or fallback_website), whatsapp


def _extract_district(adm_div: Any) -> str:
    """Извлечь название района города из ``adm_div`` 2ГИС."""
    if not isinstance(adm_div, list):
        return ""
    fallback_area = ""
    for entry in adm_div:
        if not isinstance(entry, dict):
            continue
        etype = str(entry.get("type") or "").strip().lower()
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        if etype == "district":
            return name[:100]
        if etype == "district_area" and not fallback_area:
            fallback_area = name[:100]
    return fallback_area


def _extract_coords(item: dict[str, Any]) -> tuple[float | None, float | None]:
    """Извлечь ``(lat, lon)`` из ``point`` или ``geometry.centroid`` 2ГИС."""
    point = item.get("point")
    if isinstance(point, dict):
        try:
            lat = round(float(point["lat"]), 6)
            lon = round(float(point["lon"]), 6)
            return lat, lon
        except (KeyError, TypeError, ValueError):
            pass

    geom = item.get("geometry")
    if isinstance(geom, dict):
        centroid = str(geom.get("centroid") or "")
        match = _CENTROID_POINT_RE.search(centroid)
        if match:
            try:
                lon = round(float(match.group(1)), 6)
                lat = round(float(match.group(2)), 6)
                return lat, lon
            except ValueError:
                pass

    return None, None


def _extract_clean_name(item: dict[str, Any], categories: list[str]) -> str:
    """Вернуть чистое название клуба, убрав дублирующий суффикс категории из 2ГИС."""
    raw_name = str(item.get("name") or "").strip()
    name_ex = item.get("name_ex")
    if isinstance(name_ex, dict):
        primary = str(name_ex.get("primary") or "").strip()
        extension = str(name_ex.get("extension") or "").strip()
        if primary and extension and raw_name.startswith(f"{primary},"):
            ext_low = extension.lower()
            rubric_lows = {c.lower() for c in categories}
            generic_ext = (
                ext_low in rubric_lows
                or "теннис" in ext_low
                or "падел" in ext_low
                or "спорт" in ext_low
                or "клуб" in ext_low
                or "корт" in ext_low
            )
            if generic_ext and len(primary) >= 2:
                return primary
    return raw_name


def _parse_twogis_item(
    item: dict[str, Any],
    *,
    default_city: str,
    venue_sport: str = "tennis",
) -> DiscoveredOrg | None:
    """Разобрать один элемент ``result.items[]`` ответа 2ГИС Places API 3.0."""
    item_type = str(item.get("type") or "branch").strip().lower()
    if item_type and item_type != "branch":
        return None

    categories = [
        str(rubric.get("name") or "").strip()
        for rubric in (item.get("rubrics") or [])
        if isinstance(rubric, dict) and rubric.get("name")
    ]
    purpose_name = str(item.get("purpose_name") or "").strip()
    if purpose_name and purpose_name not in categories:
        categories.append(purpose_name)

    name = _extract_clean_name(item, categories)
    if not name:
        return None

    if not is_relevant_org(name, categories, venue_sport=venue_sport):
        return None

    full_address = str(
        item.get("full_address_name") or item.get("full_name") or ""
    ).strip()
    address_name = str(item.get("address_name") or "").strip()
    raw_address = (
        strip_city_prefix_from_address(address_name, default_city)
        if address_name
        else ""
    )
    address = resolve_clean_address(
        raw_address,
        full_address=full_address,
        city=default_city,
    )
    district = _extract_district(item.get("adm_div"))
    lat, lon = _extract_coords(item)
    phone, website, whatsapp = _extract_contacts(item.get("contact_groups"))
    working_hours = _format_twogis_schedule(item.get("schedule"))

    external_id = str(item.get("id") or "").strip()
    if not external_id:
        external_id = f"{name.lower()}|{address.lower()}"[:120]

    raw: dict[str, Any] = {
        "id": external_id,
        "source": "2gis",
        "categories": categories,
        "full_address": full_address,
        "district": district,
    }
    if external_id.isdigit():
        raw["url_2gis"] = f"https://2gis.ru/firm/{external_id}"

    return DiscoveredOrg(
        external_id=external_id[:120],
        name=name[:200],
        city=default_city.strip()[:100],
        address=address[:255],
        full_address=full_address,
        district=district[:100],
        latitude=lat,
        longitude=lon,
        phone=phone,
        whatsapp=whatsapp,
        website=website,
        working_hours=working_hours,
        categories=categories,
        raw=raw,
        external_source="2gis",
    )


def search_organizations_twogis(
    *,
    city: str,
    venue_sport: str = "tennis",
    max_results: int = 30,
    start_page: int = 1,
    skip_predicate: Callable[[DiscoveredOrg], bool] | None = None,
    stats: OrgSearchStats | None = None,
    api_key: str | None = None,
) -> list[DiscoveredOrg]:
    """Найти теннисные/падел-клубы в городе через 2ГИС Places API (Catalog 3.0).

    Args:
        city: Город поиска.
        venue_sport: Вид спорта (``tennis``, ``padel``, ``both``).
        max_results: Максимум новых организаций за запуск (1..100).
        start_page: Стартовая страница выдачи (1-based, 1 стр. = 10 орг.).
        skip_predicate: Опциональный фильтр — если возвращает True, организация
            пропускается и не засчитывается в ``max_results``.
        stats: Опциональный контейнер для возврата метаданных пагинации и пропусков.
        api_key: Явный ключ 2ГИС (иначе берётся из настроек).

    Returns:
        list[DiscoveredOrg]: Найденные (и не пропущенные) организации.
    """
    resolved_key = (api_key if api_key is not None else get_twogis_api_key()).strip()
    if not resolved_key:
        raise TwoGisSearchError(
            "Не задан API-ключ 2ГИС Places API (переменная окружения TWOGIS_API_KEY). "
            "Создайте бесплатный демо-ключ на 30 дней в личном кабинете platform.2gis.ru "
            "и добавьте TWOGIS_API_KEY в переменные окружения, либо выберите источник «Яндекс Поиск»."
        )

    clean_city = (city or "").strip()
    if not clean_city:
        raise TwoGisSearchError("Укажите город для поиска.")

    city_id = _resolve_city_id(clean_city, api_key=resolved_key)
    sport_key = venue_sport if venue_sport in TWOGIS_SPORT_RUBRICS else "tennis"
    queries = SPORT_QUERIES.get(sport_key, SPORT_QUERIES["tennis"])
    limit = max(1, min(int(max_results), 100))
    first_page = max(1, min(int(start_page), TWOGIS_MAX_PAGE))
    if skip_predicate is not None:
        pages_budget = min(25, max(10, math.ceil(limit / TWOGIS_PAGE_SIZE) * 3 + 2))
    else:
        pages_budget = min(10, max(1, math.ceil(limit / TWOGIS_PAGE_SIZE) + 1))
    end_page = min(TWOGIS_MAX_PAGE, first_page + pages_budget - 1)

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

    seen_ids: set[str] = set()
    found: list[DiscoveredOrg] = []

    def collect_pages(
        base_params: dict[str, str | int],
        *,
        query_label: str,
        tolerate_bad_rubric: bool = False,
    ) -> bool:
        """Запросить страницы 2ГИС по заданным параметрам и добавить подходящие клубы.

        Returns:
            bool: True, если 2ГИС вернул хотя бы одну организацию по этому запросу
            (даже если все они были отфильтрованы или пропущены как существующие).
        """
        query_had_items = False
        query_has_more = False
        query_next_page: int | None = None
        query_total_recorded = False

        for page in range(first_page, end_page + 1):
            if len(found) >= limit:
                break

            params: dict[str, str | int] = {
                "key": resolved_key,
                "type": "branch",
                "locale": "ru_RU",
                "fields": _TWOGIS_FIELDS,
                "page": page,
                "page_size": TWOGIS_PAGE_SIZE,
                **base_params,
            }
            code, detail, items, total = _request_twogis_items(params)
            if code == 404:
                # В 2ГИС meta.code=404 (itemNotFound) означает «ничего не найдено».
                query_has_more = False
                query_next_page = None
                break
            if code != 200:
                if tolerate_bad_rubric and page == 1 and code == 400:
                    # Неподдерживаемая рубрика в регионе/тарифе — перейдём к текстовому поиску.
                    logger.info(
                        "2ГИС Places API: рубрика '{}' отклонена ({}), "
                        "используем текстовый поиск",
                        query_label,
                        detail,
                    )
                    return False
                # Демо-ключ 2ГИС ограничивает пагинацию 5 страницами (page <= 5).
                # Если первые страницы уже получены, мягко завершаем текущий запрос;
                # если запрос сразу стартовал с page > 5 и не получил ни одной страницы —
                # сообщаем понятную причину пользователю.
                if page > TWOGIS_DEMO_MAX_PAGE and code in (400, 403):
                    search_stats.hit_page_limit = True
                    search_stats.note = (
                        f"Достигнут лимит страниц 2ГИС (после стр. {page - 1}): "
                        f"демо-ключ отдаёт только первые {TWOGIS_DEMO_MAX_PAGE} страниц "
                        f"(до {TWOGIS_DEMO_MAX_PAGE * TWOGIS_PAGE_SIZE} организаций)."
                    )
                    logger.info(
                        "2ГИС Places API: достигнут лимит страниц ({}) для запроса '{}': {}",
                        page,
                        query_label,
                        detail,
                    )
                    if page == first_page and search_stats.pages_fetched == 0:
                        raise TwoGisSearchError(
                            f"2ГИС Places API отклонил страницу {page} "
                            f"(вероятно, ограничение демо-ключа: доступны только страницы "
                            f"1–{TWOGIS_DEMO_MAX_PAGE}, до "
                            f"{TWOGIS_DEMO_MAX_PAGE * TWOGIS_PAGE_SIZE} организаций). "
                            "Для поиска дальше нужен коммерческий ключ 2ГИС или источник "
                            f"«Яндекс Поиск». Ответ: {detail}"
                        )
                    query_has_more = False
                    query_next_page = None
                    break
                if code == 403:
                    raise TwoGisSearchError(
                        "2ГИС Places API вернул 403 (доступ запрещён): проверьте "
                        "TWOGIS_API_KEY, срок действия демо-ключа или подписки и лимиты "
                        f"в platform.2gis.ru. Ответ: {detail}"
                    )
                raise TwoGisSearchError(
                    f"2ГИС Places API вернул ошибку {code}: {detail}"
                )

            search_stats.pages_fetched += 1
            search_stats.last_page = max(search_stats.last_page, page)
            if total > 0 and not query_total_recorded:
                search_stats.api_total = (search_stats.api_total or 0) + total
                query_total_recorded = True

            if not items:
                query_has_more = False
                query_next_page = None
                break

            query_had_items = True
            page_fully_consumed = True
            for item in items:
                if len(found) >= limit:
                    page_fully_consumed = False
                    break
                org = _parse_twogis_item(
                    item,
                    default_city=clean_city,
                    venue_sport=sport_key,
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

            if not page_fully_consumed:
                query_has_more = True
                query_next_page = page
                break

            reached_end = len(items) < TWOGIS_PAGE_SIZE or (
                total > 0 and page * TWOGIS_PAGE_SIZE >= total
            )
            if reached_end:
                query_has_more = False
                query_next_page = None
                break

            query_has_more = True
            query_next_page = page + 1
            if len(found) >= limit:
                break

        if (
            query_has_more
            and query_next_page is not None
            and not search_stats.hit_page_limit
        ):
            if query_next_page <= TWOGIS_MAX_PAGE:
                search_stats.has_more = True
                if (
                    search_stats.next_page is None
                    or query_next_page < search_stats.next_page
                ):
                    search_stats.next_page = query_next_page
            else:
                search_stats.hit_page_limit = True
                search_stats.note = f"Достигнут максимальный предел пагинации ({TWOGIS_MAX_PAGE} страниц)."

        return query_had_items

    if city_id:
        # Основной путь: точный поиск по рубрикам теннисных/падел-кортов в городе.
        rubric_had_items = False
        for rubric_id in TWOGIS_SPORT_RUBRICS[sport_key]:
            if len(found) >= limit:
                break
            had_items = collect_pages(
                {"city_id": city_id, "rubric_id": rubric_id},
                query_label=f"rubric_id={rubric_id}",
                tolerate_bad_rubric=True,
            )
            rubric_had_items = rubric_had_items or had_items
        if not found and not rubric_had_items and first_page == 1:
            # Рубрики не дали результатов или не поддерживаются — пробуем текстовые запросы.
            logger.info(
                "2ГИС Places API: рубрики не дали результатов для '{}', "
                "пробуем текстовые запросы",
                clean_city,
            )
            for query in queries:
                if len(found) >= limit:
                    break
                collect_pages(
                    {"city_id": city_id, "q": query},
                    query_label=query,
                )
    else:
        # Если город не найден в adm_div 2ГИС, используем текстовые запросы.
        for query in queries:
            if len(found) >= limit:
                break
            collect_pages(
                {"q": f"{query} {clean_city}"},
                query_label=query,
            )

    if not search_stats.note:
        if search_stats.has_more and search_stats.next_page is not None:
            if search_stats.api_total:
                approx_pages = math.ceil(search_stats.api_total / TWOGIS_PAGE_SIZE)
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
        "2ГИС Places API: город={} city_id={} спорт={} стр={}..{} "
        "найдено={} пропущено={} след_стр={}",
        clean_city,
        city_id or "-",
        sport_key,
        first_page,
        search_stats.last_page or first_page,
        len(found),
        search_stats.skipped_existing,
        search_stats.next_page or "-",
    )
    return found
