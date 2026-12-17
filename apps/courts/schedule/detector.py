"""Автоматическое определение виджетов онлайн-бронирования на сайтах клубов."""

from __future__ import annotations

import html as html_lib
import json
import re
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from loguru import logger

from apps.courts.models import CourtScheduleProvider

from .providers.base import BROWSER_USER_AGENT, DEFAULT_HTTP_TIMEOUT
from .providers.lundapadel import probe_lundapadel_club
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
_FITNESS1C_CLUB_URL_RE = re.compile(
    rf"https?://(?:www\.)?fitness1c\.ru/club/({_UUID_PATTERN})([^\s'\"<>]*)",
    re.IGNORECASE,
)
_LUNDAPADEL_WIDGET_RE = re.compile(
    r"app\.lundapadel\.(?:ru|com)/booking-widget\.js",
    re.IGNORECASE,
)
_LUNDAPADEL_PREFERRED_CLUBS_RE = re.compile(
    r"preferredClubs\s*[:=]\s*\[([^\]]+)\]",
    re.IGNORECASE | re.DOTALL,
)
_LUNDAPADEL_SPORT_TYPES_RE = re.compile(
    r"sportTypes\s*[:=]\s*['\"]([A-Z_,]+)['\"]",
    re.IGNORECASE,
)
_UUID_RE = re.compile(_UUID_PATTERN, re.IGNORECASE)
_BOOKING_LINK_RE = re.compile(
    r"<a\b[^>]*href\s*=\s*['\"]([^'\"#]+)['\"][^>]*>(.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)
_BOOKING_HREF_KW_RE = re.compile(
    r"(bron|book|rent|arend|raspis|sched|timetable|online|zapis|court|kort|tennis|padel)",
    re.IGNORECASE,
)
_BOOKING_TEXT_KW_RE = re.compile(
    r"(забронир|брон|аренд|расписан|онлайн|запис|свободн|корт)",
    re.IGNORECASE,
)
_SKIP_STATIC_EXTS = (
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".svg",
    ".pdf",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".zip",
    ".mp4",
    ".css",
    ".js",
)
_MOBIFITNESS_RE = re.compile(
    r"mobifitness\.ru|com\.mobifitness\.([a-z0-9_]+)",
    re.IGNORECASE,
)
_YANDEX_METRIKA_COUNTER_LIMIT = 5
_YANDEX_METRIKA_DIRECT_RES = (
    re.compile(r"""\bym\s*\(\s*["']?(\d{5,12})["']?\s*[,)]""", re.IGNORECASE),
    re.compile(r"""\byaCounter(\d{5,12})\b""", re.IGNORECASE),
    re.compile(
        r"""mc\.yandex\.(?:ru|com)/(?:metrika/)?watch/(\d{5,12})""",
        re.IGNORECASE,
    ),
    re.compile(
        r"""new\s+Ya\.Metrika2?\s*\(\s*\{[^}]{0,500}?\bid\s*:\s*["']?(\d{5,12})""",
        re.IGNORECASE | re.DOTALL,
    ),
)
_YANDEX_METRIKA_LIST_RE = re.compile(
    r"""["']?(?:yandex[_\- ]?metrics?|yandexMetrikaIds?|metrika[_\- ]?ids?)["']?"""
    r"""\s*[:=]\s*\[([^\]]{0,1000})\]""",
    re.IGNORECASE | re.DOTALL,
)
_YANDEX_METRIKA_SCALAR_RE = re.compile(
    r"""["']?(?:yandex[_\- ]?metrika(?:_?id)?|metrika[_\- ]?id)["']?"""
    r"""\s*[:=]\s*["']?(\d{5,12})["']?""",
    re.IGNORECASE,
)
_NUMBER_RE = re.compile(r"\b(\d{5,12})\b")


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

    for f1c_match in _FITNESS1C_CLUB_URL_RE.finditer(clean_html):
        api_key = f1c_match.group(1)
        tail = html_lib.unescape(f1c_match.group(2) or "")
        club_id = ""
        if "?" in tail:
            qs = parse_qs(tail.split("?", 1)[1])
            if qs.get("club_id"):
                club_id = str(qs["club_id"][0]).strip()
        _register(api_key, club_id=club_id)

    if _RESERVI_SCRIPT_RE.search(clean_html):
        for salon_match in _RESERVI_SALON_RE.finditer(clean_html):
            _register(salon_match.group(1))

    return list(by_key.items())


def _extract_lundapadel_widgets(clean_html: str) -> list[tuple[str, dict[str, str]]]:
    """Извлечь клубы LundaPadel (``club_uid`` и опциональный ``sport_type``) из HTML."""
    if not _LUNDAPADEL_WIDGET_RE.search(clean_html):
        return []

    sport_type = ""
    sport_match = _LUNDAPADEL_SPORT_TYPES_RE.search(clean_html)
    if sport_match:
        raw_sports = [
            s.strip().upper() for s in sport_match.group(1).split(",") if s.strip()
        ]
        if raw_sports:
            sport_type = raw_sports[0]

    by_uid: dict[str, dict[str, str]] = {}
    for clubs_match in _LUNDAPADEL_PREFERRED_CLUBS_RE.finditer(clean_html):
        for uid_match in _UUID_RE.finditer(clubs_match.group(1)):
            uid = uid_match.group(0).lower()
            cfg = by_uid.setdefault(uid, {})
            if sport_type and "sport_type" not in cfg:
                cfg["sport_type"] = sport_type
    return list(by_uid.items())


def _extract_yandex_metrika_ids(source: str) -> list[str]:
    """Извлечь ID счётчиков Яндекс.Метрики из HTML/JS страницы."""
    found: list[str] = []
    seen: set[str] = set()
    text = source or ""

    def _add(raw: str) -> None:
        counter_id = raw.strip()
        if (
            counter_id.isdigit()
            and counter_id not in seen
            and len(found) < _YANDEX_METRIKA_COUNTER_LIMIT
        ):
            seen.add(counter_id)
            found.append(counter_id)

    for pattern in _YANDEX_METRIKA_DIRECT_RES:
        for match in pattern.finditer(text):
            _add(match.group(1))
    for list_match in _YANDEX_METRIKA_LIST_RE.finditer(text):
        for number_match in _NUMBER_RE.finditer(list_match.group(1)):
            _add(number_match.group(1))
    for scalar_match in _YANDEX_METRIKA_SCALAR_RE.finditer(text):
        _add(scalar_match.group(1))
    return found


def _collect_ytm_html_fragments(data: object) -> list[str]:
    """Собрать HTML-фрагменты тегов из JSON-конфигурации Яндекс.Метрики (YTM)."""
    fragments: list[str] = []

    def _walk(node: object) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(value, str):
                    lowered = value.lower()
                    key_is_html = isinstance(key, str) and key.lower() == "html"
                    if key_is_html or "<script" in lowered or "<iframe" in lowered:
                        fragments.append(value)
                        continue
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(data)
    return fragments


def _fetch_yandex_metrika_tags(
    counter_ids: list[str],
    *,
    http: requests.Session,
    timeout: int,
) -> str:
    """Загрузить HTML-теги из YTM-конфигурации найденных счётчиков Метрики."""
    chunks: list[str] = []
    for counter_id in counter_ids:
        url = f"https://mc.yandex.ru/ytm-config/{counter_id}?wmode=7"
        try:
            resp = http.get(url, timeout=timeout)
            if not resp.ok:
                continue
            try:
                payload = resp.json()
            except ValueError:
                payload = None
            if payload is None:
                chunks.append(resp.text)
            else:
                chunks.extend(_collect_ytm_html_fragments(payload))
        except requests.RequestException as exc:
            logger.warning(
                "Не удалось загрузить конфигурацию YTM Яндекс.Метрики | "
                "counter_id={} err={}",
                counter_id,
                exc,
            )
    return "\n".join(chunks)[:200_000]


def _find_booking_subpage_urls(
    clean_html: str,
    base_url: str,
    *,
    max_links: int = 3,
) -> list[str]:
    """Найти наиболее вероятные внутренние страницы расписания/бронирования на том же домене."""
    parsed_base = urlparse(base_url)
    base_host = parsed_base.netloc.lower().removeprefix("www.")
    base_norm = base_url.rstrip("/")
    scored: list[tuple[int, str]] = []
    seen: set[str] = {base_norm}

    for href, raw_text in _BOOKING_LINK_RE.findall(clean_html):
        cleaned_href = html_lib.unescape(href).strip()
        if not cleaned_href or cleaned_href.startswith(
            ("mailto:", "tel:", "javascript:")
        ):
            continue
        full_url = urljoin(base_url, cleaned_href).split("#", 1)[0]
        parsed = urlparse(full_url)
        if parsed.scheme not in ("http", "https"):
            continue
        if parsed.netloc.lower().removeprefix("www.") != base_host:
            continue
        norm_url = full_url.rstrip("/")
        if norm_url in seen:
            continue
        if parsed.path.lower().endswith(_SKIP_STATIC_EXTS):
            continue
        seen.add(norm_url)

        link_text = re.sub(r"<[^>]+>", " ", raw_text).strip()
        score = 0
        if _BOOKING_TEXT_KW_RE.search(link_text):
            score += 3
        if _BOOKING_HREF_KW_RE.search(f"{parsed.path}?{parsed.query}"):
            score += 3
        # Приоритет коротким путям вроде /rent, /schedule, /arenda, /timetable
        if score >= 3:
            depth = len([seg for seg in parsed.path.split("/") if seg])
            if depth <= 2:
                score += 1
            scored.append((score, full_url))

    scored.sort(key=lambda item: (-item[0], len(item[1])))
    return [url for _, url in scored[:max_links]]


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
    http = session

    # Некоторые сайты подключают виджеты бронирования через теги Яндекс.Метрики
    # (YTM): в HTML остаётся только ID счётчика, а скрипт виджета приходит из
    # конфигурации https://mc.yandex.ru/ytm-config/<id>.
    if fetch_linked_widgets:
        metrika_ids = _extract_yandex_metrika_ids(clean_html)
        if metrika_ids:
            if http is None:
                http = requests.Session()
                http.headers.update({"User-Agent": BROWSER_USER_AGENT})
            metrika_html = _fetch_yandex_metrika_tags(
                metrika_ids,
                http=http,
                timeout=timeout,
            )
            if metrika_html:
                clean_html = f"{clean_html}\n{metrika_html}"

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

    # 5. LundaPadel (виджет app.lundapadel.ru/booking-widget.js + preferredClubs)
    lunda_widgets = _extract_lundapadel_widgets(clean_html)
    if lunda_widgets:
        for club_uid, cfg in lunda_widgets:
            supported = True
            note = "LundaPadel"
            if fetch_linked_widgets:
                if http is None:
                    http = requests.Session()
                    http.headers.update({"User-Agent": BROWSER_USER_AGENT})
                lunda_probe = probe_lundapadel_club(
                    club_uid,
                    session=http,
                    timeout=timeout,
                )
                if lunda_probe is not None:
                    ok, sports, err_mess = lunda_probe
                    if not ok:
                        supported = False
                        note = f"LundaPadel ({err_mess})"
                    elif sports:
                        if "sport_type" not in cfg:
                            cfg["sport_type"] = sports[0]
                        note = f"LundaPadel ({', '.join(sports)})"
            _add(
                DetectedScheduleSource(
                    provider=str(CourtScheduleProvider.LUNDAPADEL),
                    external_id=club_uid,
                    booking_url=page_url,
                    config=cfg,
                    supported=supported,
                    note=note,
                )
            )

    # 6. Информационное определение пока неподдерживаемых популярных CRM (для отчёта аудита)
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
    follow_booking_links: bool = True,
    max_subpages: int = 3,
) -> list[DetectedScheduleSource]:
    """Скачать страницу по URL и определить виджеты онлайн-бронирования.

    Если на стартовой странице поддерживаемый виджет не найден, опционально
    проверяет до ``max_subpages`` внутренних ссылок с ключевыми словами
    бронирования/расписания (например, ``/rent``, ``/schedule``, ``/arenda``).

    Args:
        url: URL сайта корта или страницы бронирования.
        session: Необязательная HTTP-сессия.
        timeout: Таймаут запроса в секундах.
        follow_booking_links: Переходить ли по внутренним ссылкам бронирования/расписания.
        max_subpages: Максимальное количество внутренних страниц для проверки.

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

    final_url = resp.url or cleaned
    found = detect_schedule_sources_from_html(
        resp.text,
        page_url=final_url,
        fetch_linked_widgets=True,
        session=http,
        timeout=timeout,
    )

    if (
        not follow_booking_links
        or max_subpages <= 0
        or any(item.supported for item in found)
    ):
        return found

    clean_html = _HTML_COMMENT_RE.sub("", resp.text or "")
    subpage_urls = _find_booking_subpage_urls(
        clean_html,
        final_url,
        max_links=max_subpages,
    )
    seen_keys = {(item.provider, item.external_id) for item in found}

    for sub_url in subpage_urls:
        try:
            sub_resp = http.get(sub_url, timeout=timeout, allow_redirects=True)
            if not sub_resp.ok:
                continue
        except requests.RequestException:
            continue

        sub_items = detect_schedule_sources_from_html(
            sub_resp.text,
            page_url=sub_resp.url or sub_url,
            fetch_linked_widgets=True,
            session=http,
            timeout=timeout,
        )
        for item in sub_items:
            key = (item.provider, item.external_id)
            if key not in seen_keys:
                seen_keys.add(key)
                found.append(item)
        if any(item.supported for item in found):
            break

    return found
