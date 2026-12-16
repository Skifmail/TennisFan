"""Автоматическое определение виджетов онлайн-бронирования на сайтах клубов."""

from __future__ import annotations

import html as html_lib
import json
import re
from urllib.parse import urlparse

import requests
from loguru import logger

from apps.courts.models import CourtScheduleProvider

from .providers.base import BROWSER_USER_AGENT, DEFAULT_HTTP_TIMEOUT
from .providers.reservi import probe_reservi_rental_rooms
from .providers.vivacrm import extract_vivacrm_widget_params
from .types import DetectedScheduleSource

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_FINDSPORT_RE = re.compile(
    r"https?://(?:[\w-]+\.)?findsport\.ru/playground/(\d+)",
    re.IGNORECASE,
)
_YCLIENTS_HOST_RE = re.compile(
    r"https?://([wnb])(\d{4,9})\.yclients\.(?:com|ru)([^\s'\"<>]*)",
    re.IGNORECASE,
)
_YCLIENTS_COMPANY_RE = re.compile(
    r"yclients\.(?:com|ru)/company/(\d{4,9})",
    re.IGNORECASE,
)
_VIVACRM_WIDGET_JS_RE = re.compile(
    r"https?://supadb\.vivacrm\.ru/storage/v1/object/public/widgets/([0-9a-f-]{36})\.js",
    re.IGNORECASE,
)
_VIVACRM_TENANT_RE = re.compile(
    r"https?://(?:cabinet|api)\.vivacrm\.ru/(?:end-user/api/v\d/)?([A-Za-z0-9_-]{4,16})",
    re.IGNORECASE,
)
_RESERVI_SCRIPT_RE = re.compile(
    r"reservi\.ru/widget-fit1c",
    re.IGNORECASE,
)
_UUID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_RESERVI_TAG_RE = re.compile(
    rf"<(?:script|div)\b[^>]*data-fit-(?:salon-id|apikey)\s*=\s*['\"]({_UUID_PATTERN})['\"][^>]*>",
    re.IGNORECASE | re.DOTALL,
)
_RESERVI_DATA_ATTR_RE = re.compile(
    rf"data-fit-(?:salon-id|apikey)\s*=\s*['\"]({_UUID_PATTERN})['\"]",
    re.IGNORECASE,
)
_RESERVI_SALON_RE = re.compile(
    rf"salon_id\s*[:=]\s*['\"]({_UUID_PATTERN})['\"]",
    re.IGNORECASE,
)
_RESERVI_DATA_SETTINGS_RE = re.compile(
    r"data-settings\s*=\s*(?:'([^']*)'|\"([^\"]*)\")",
    re.IGNORECASE | re.DOTALL,
)
_MOBIFITNESS_RE = re.compile(
    r"mobifitness\.ru|com\.mobifitness\.([a-z0-9_]+)",
    re.IGNORECASE,
)


def _extract_reservi_widgets(clean_html: str) -> list[tuple[str, dict[str, str]]]:
    """Извлечь виджеты 1С:Фитнес / Reservi (``api_key`` и опциональный ``club_id``) из HTML."""
    by_key: dict[str, dict[str, str]] = {}

    def _register(raw_key: str, club_id: str = "") -> None:
        key = raw_key.strip().lower()
        if not key:
            return
        cfg = by_key.setdefault(key, {})
        if club_id and "club_id" not in cfg:
            cfg["club_id"] = club_id

    for tag_match in _RESERVI_TAG_RE.finditer(clean_html):
        api_key = tag_match.group(1)
        club_id = ""
        settings_match = _RESERVI_DATA_SETTINGS_RE.search(tag_match.group(0))
        if settings_match:
            raw_json = html_lib.unescape(
                settings_match.group(1) or settings_match.group(2) or ""
            ).strip()
            if raw_json:
                try:
                    parsed = json.loads(raw_json)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    url_data = parsed.get("url_data")
                    if isinstance(url_data, dict) and url_data.get("club_id"):
                        club_id = str(url_data["club_id"]).strip()
        _register(api_key, club_id=club_id)

    for attr_match in _RESERVI_DATA_ATTR_RE.finditer(clean_html):
        _register(attr_match.group(1))

    if _RESERVI_SCRIPT_RE.search(clean_html):
        for salon_match in _RESERVI_SALON_RE.finditer(clean_html):
            _register(salon_match.group(1))

    return list(by_key.items())


def _extract_origin(url: str) -> str:
    """Вернуть схему и хост URL для передачи Origin/Referer."""
    parsed = urlparse(url)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return ""


def detect_schedule_sources_from_html(
    html: str,
    page_url: str = "",
    *,
    fetch_linked_widgets: bool = True,
    session: requests.Session | None = None,
    timeout: int = DEFAULT_HTTP_TIMEOUT,
) -> list[DetectedScheduleSource]:
    """Найти поддерживаемые и известные виджеты бронирования в HTML-коде сайта.

    Args:
        html: HTML-код страницы клуба.
        page_url: Исходный URL страницы клуба.
        fetch_linked_widgets: Докачивать ли JS виджета VivaCRM для извлечения tenantKey/masterServiceId.
        session: Необязательная HTTP-сессия.
        timeout: Таймаут HTTP-запросов в секундах.

    Returns:
        list[DetectedScheduleSource]: Список обнаруженных источников без дубликатов.
    """
    found: list[DetectedScheduleSource] = []
    seen: set[tuple[str, str]] = set()
    origin = _extract_origin(page_url)
    clean_html = _HTML_COMMENT_RE.sub("", html or "")

    def _add(item: DetectedScheduleSource) -> None:
        key = (item.provider, item.external_id)
        if key not in seen:
            seen.add(key)
            found.append(item)

    # 1. FindSport (в ссылке или самом URL)
    for source_text in (page_url, clean_html):
        for match in _FINDSPORT_RE.finditer(source_text or ""):
            pid = match.group(1)
            _add(
                DetectedScheduleSource(
                    provider=str(CourtScheduleProvider.FINDSPORT),
                    external_id=pid,
                    booking_url=f"https://findsport.ru/playground/{pid}",
                    supported=True,
                    note="FindSport playground",
                )
            )

    # 2. VivaCRM (JS-виджет на supadb.vivacrm.ru)
    http = session
    for match in _VIVACRM_WIDGET_JS_RE.finditer(clean_html):
        widget_url = match.group(0)
        widget_uuid = match.group(1)
        tenant_key: str | None = None
        master_service_id: str | None = None
        if fetch_linked_widgets:
            if http is None:
                http = requests.Session()
                http.headers.update({"User-Agent": BROWSER_USER_AGENT})
            try:
                resp = http.get(widget_url, timeout=timeout)
                if resp.ok:
                    tenant_key, master_service_id = extract_vivacrm_widget_params(
                        resp.text
                    )
            except requests.RequestException as exc:
                logger.warning(
                    "Не удалось скачать VivaCRM widget.js | url={} err={}",
                    widget_url,
                    exc,
                )

        if tenant_key and master_service_id:
            cfg = {
                "master_service_id": master_service_id,
                "widget_url": widget_url,
            }
            if origin:
                cfg["origin"] = origin
            _add(
                DetectedScheduleSource(
                    provider=str(CourtScheduleProvider.VIVACRM),
                    external_id=tenant_key,
                    booking_url=page_url,
                    config=cfg,
                    supported=True,
                    note="VivaCRM widget (tenantKey + masterServiceId извлечены)",
                )
            )
        else:
            cfg = {"widget_url": widget_url}
            if origin:
                cfg["origin"] = origin
            _add(
                DetectedScheduleSource(
                    provider=str(CourtScheduleProvider.VIVACRM),
                    external_id=widget_uuid,
                    booking_url=page_url,
                    config=cfg,
                    supported=True,
                    note="VivaCRM widget JS (параметры подтянутся при синхронизации)",
                )
            )

    # 3. YCLIENTS (виджеты w/n/b{id}.yclients.com|ru или ссылки /company/{id})
    for source_text in (page_url, clean_html):
        for match in _YCLIENTS_HOST_RE.finditer(source_text or ""):
            form_id = match.group(2)
            _add(
                DetectedScheduleSource(
                    provider=str(CourtScheduleProvider.YCLIENTS),
                    external_id=form_id,
                    booking_url=f"https://n{form_id}.yclients.com/",
                    supported=True,
                    note="YCLIENTS форма онлайн-записи",
                )
            )
        for match in _YCLIENTS_COMPANY_RE.finditer(source_text or ""):
            company_id = match.group(1)
            # Если форма уже найдена, company_id всё равно может пригодиться.
            if not any(
                item.provider == str(CourtScheduleProvider.YCLIENTS) for item in found
            ):
                _add(
                    DetectedScheduleSource(
                        provider=str(CourtScheduleProvider.YCLIENTS),
                        external_id=company_id,
                        booking_url=page_url,
                        config={"company_id": int(company_id), "is_company_id": True},
                        supported=True,
                        note="YCLIENTS company_id",
                    )
                )

    # 4. 1С:Фитнес / Reservi (виджеты widget-fit1c.v2/v4, data-fit-salon-id, data-fit-apikey)
    reservi_widgets = _extract_reservi_widgets(clean_html)
    if reservi_widgets:
        for api_key, cfg in reservi_widgets:
            supported = True
            note = "1С:Фитнес / Reservi"
            if fetch_linked_widgets:
                if http is None:
                    http = requests.Session()
                    http.headers.update({"User-Agent": BROWSER_USER_AGENT})
                probe = probe_reservi_rental_rooms(
                    api_key,
                    club_id=cfg.get("club_id"),
                    session=http,
                    timeout=timeout,
                )
                if probe is not None:
                    ok, rooms_count, err_mess = probe
                    if not ok:
                        supported = False
                        note = f"1С:Фитнес / Reservi ({err_mess})"
                    elif rooms_count == 0:
                        supported = False
                        note = "1С:Фитнес / Reservi (виджет без раздела аренды кортов)"
                    else:
                        supported = True
                        note = f"1С:Фитнес / Reservi (площадок аренды: {rooms_count})"
            _add(
                DetectedScheduleSource(
                    provider=str(CourtScheduleProvider.RESERVI),
                    external_id=api_key,
                    booking_url=page_url,
                    config=cfg,
                    supported=supported,
                    note=note,
                )
            )
    elif _RESERVI_SCRIPT_RE.search(clean_html):
        _add(
            DetectedScheduleSource(
                provider=str(CourtScheduleProvider.RESERVI),
                external_id="unknown",
                booking_url=page_url,
                supported=False,
                note="1С:Фитнес / Reservi (виджет найден, но api_key/salon_id не извлечён)",
            )
        )

    # 5. Информационное определение пока неподдерживаемых популярных CRM (для отчёта аудита)
    mobi_match = _MOBIFITNESS_RE.search(clean_html)
    if mobi_match:
        _add(
            DetectedScheduleSource(
                provider="mobifitness",
                external_id=mobi_match.group(1) or "detected",
                booking_url=page_url,
                supported=False,
                note="Mobifitness (обнаружен, адаптер не подключён)",
            )
        )

    return found


def detect_schedule_sources_for_url(
    url: str,
    *,
    session: requests.Session | None = None,
    timeout: int = DEFAULT_HTTP_TIMEOUT,
) -> list[DetectedScheduleSource]:
    """Скачать страницу по URL и определить виджеты онлайн-бронирования.

    Args:
        url: URL сайта корта или страницы бронирования.
        session: Необязательная HTTP-сессия.
        timeout: Таймаут запроса в секундах.

    Returns:
        list[DetectedScheduleSource]: Обнаруженные источники расписания.
    """
    cleaned = (url or "").strip()
    if not cleaned:
        return []
    if not cleaned.startswith(("http://", "https://")):
        cleaned = f"https://{cleaned}"

    # Сначала пробуем распознать сам URL (например, если в website сразу ссылка на FindSport/YCLIENTS).
    direct = detect_schedule_sources_from_html(
        "",
        page_url=cleaned,
        fetch_linked_widgets=False,
    )
    if direct:
        return direct

    http = session or requests.Session()
    http.headers.setdefault("User-Agent", BROWSER_USER_AGENT)
    http.headers.setdefault("Accept-Language", "ru-RU,ru;q=0.9")

    try:
        resp = http.get(cleaned, timeout=timeout, allow_redirects=True)
        resp.raise_for_status()
    except requests.RequestException as exc:
        logger.warning(
            "Не удалось загрузить сайт клуба для автодетекта | url={} err={}",
            cleaned,
            exc,
        )
        return []

    return detect_schedule_sources_from_html(
        resp.text,
        page_url=resp.url or cleaned,
        fetch_linked_widgets=True,
        session=http,
        timeout=timeout,
    )
