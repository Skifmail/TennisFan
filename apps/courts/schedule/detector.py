"""Автоматическое определение виджетов онлайн-бронирования на сайтах клубов."""

from __future__ import annotations

import html as html_lib
import json
import re
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from loguru import logger

from apps.courts.models import CourtScheduleProvider

from .providers.base import BROWSER_USER_AGENT, DEFAULT_HTTP_TIMEOUT
from .providers.go2sport import (
    GO2SPORT_BASE_URL,
    extract_go2sport_club_id,
    probe_go2sport_club,
)
from .providers.lundapadel import probe_lundapadel_club
from .providers.reservi import probe_reservi_widget
from .providers.s3booking import (
    S3BOOKING_DEFAULT_BOOKING_PATH,
    extract_s3booking_services,
    extract_s3booking_site_id,
    is_s3booking_court_service,
    is_s3booking_html,
)
from .providers.vivacrm import extract_vivacrm_widget_params
from .types import DetectedScheduleSource

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_JS_LINE_COMMENT_RE = re.compile(r"(?m)^[ \t]*//[^\n]*$")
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
_RESERVI_JS_SET_ATTR_RE = re.compile(
    rf"setAttribute\s*\(\s*['\"]data-fit-(?:salon-id|apikey)['\"]\s*,\s*['\"]({_UUID_PATTERN})['\"]\s*\)",
    re.IGNORECASE,
)
_RESERVI_JS_DATASET_RE = re.compile(
    rf"dataset(?:\.(?:fitApikey|fitSalonId)|\[['\"](?:fitApikey|fitSalonId)['\"]\])\s*=\s*['\"]({_UUID_PATTERN})['\"]",
    re.IGNORECASE,
)
_RESERVI_JS_SET_SETTINGS_RE = re.compile(
    r"setAttribute\s*\(\s*['\"]data-settings['\"]\s*,\s*(?:'([^']*)'|\"([^\"]*)\")\s*\)",
    re.IGNORECASE | re.DOTALL,
)
_RESERVI_JS_DATASET_SETTINGS_RE = re.compile(
    r"dataset(?:\.settings|\[['\"]settings['\"]\])\s*=\s*(?:'([^']*)'|\"([^\"]*)\")",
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
_GO2SPORT_CLUB_URL_RE = re.compile(
    r"https?://(?:www\.)?go2sport\.ru/clubs/([a-z0-9_-]+)/?",
    re.IGNORECASE,
)
_GO2SPORT_NON_CLUB_SLUGS = frozenset(
    {
        "search-club",
        "courts-prices",
        "get-order-items",
        "search",
        "map",
        "filter",
    }
)
_UUID_RE = re.compile(_UUID_PATTERN, re.IGNORECASE)
_BOOKING_LINK_RE = re.compile(
    r"<a\b[^>]*href\s*=\s*['\"]([^'\"#]+)['\"][^>]*>(.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)
_BOOKING_HREF_KW_RE = re.compile(
    r"(bron|book|rent|arend|raspis|sched|timetable|online|zapis|court|kort|tennis|padel|"
    r"(?:^|[/._-])(?:lk|cabinet|kabinet|lichn\w*[-_]?kabinet)(?:[/._-]|$))",
    re.IGNORECASE,
)
_BOOKING_TEXT_KW_RE = re.compile(
    r"(забронир|брон|аренд|расписан|онлайн|запис|свободн|корт|личн\w*\s+кабинет)",
    re.IGNORECASE,
)
_TENNIS_PADEL_HREF_RE = re.compile(r"(tennis|padel)", re.IGNORECASE)
_TENNIS_PADEL_TEXT_RE = re.compile(r"(теннис|падел|padel)", re.IGNORECASE)
_TABLE_TENNIS_RE = re.compile(
    r"(table[-_]?tennis|настольн\w*\s+теннис|ping[-_ ]?pong|пинг[-_ ]?понг)",
    re.IGNORECASE,
)
_COURT_PRIORITY_RE = re.compile(r"(court|kort|корт)", re.IGNORECASE)
_NON_TENNIS_SUBPAGE_RE = re.compile(
    r"(football|футбол|volleyball|волейбол|basketball|баскетбол|"
    r"badminton|бадминтон|table[-_]?tennis|настольн\w*\s+теннис|ping[-_ ]?pong|пинг[-_ ]?понг|"
    r"squash|сквош|edinoborstv|единоборств|boxing|бокс|fitness|фитнес|"
    r"(?:^|[/._-])gym(?:[/._-]|$)|тренаж[её]р|pool|бассейн|hockey|хоккей|"
    r"(?:^|[/._-])ice(?:[/._-]|$)|каток|beachvolley|pljazhn|пляжн|"
    r"dance|танц|sauna|саун|spa)",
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


def _parse_reservi_settings_club_id(raw_value: str) -> str:
    """Извлечь ``club_id`` из JSON-строки ``data-settings`` виджета Reservi."""
    raw_json = html_lib.unescape(raw_value or "").strip()
    if not raw_json:
        return ""
    parsed: Any = None
    for candidate in (
        raw_json,
        raw_json.replace('\\"', '"').replace("\\'", "'"),
    ):
        try:
            parsed = json.loads(candidate)
            break
        except ValueError:
            continue
    if not isinstance(parsed, dict):
        return ""
    url_data = parsed.get("url_data")
    if isinstance(url_data, dict) and url_data.get("club_id"):
        return str(url_data["club_id"]).strip()
    if parsed.get("club_id"):
        return str(parsed["club_id"]).strip()
    return ""


def _extract_reservi_widgets(clean_html: str) -> list[tuple[str, dict[str, Any]]]:
    """Извлечь виджеты 1С:Фитнес / Reservi (``api_key`` и опциональный ``club_id``) из HTML/JS."""
    active_html = _JS_LINE_COMMENT_RE.sub("", clean_html or "")
    by_key: dict[str, dict[str, Any]] = {}

    def _register(raw_key: str, club_id: str = "") -> None:
        key = raw_key.strip().lower()
        if not key:
            return
        cfg = by_key.setdefault(key, {})
        if club_id and "club_id" not in cfg:
            cfg["club_id"] = club_id

    for tag_match in _RESERVI_TAG_RE.finditer(active_html):
        api_key = tag_match.group(1)
        club_id = ""
        settings_match = _RESERVI_DATA_SETTINGS_RE.search(tag_match.group(0))
        if settings_match:
            club_id = _parse_reservi_settings_club_id(
                settings_match.group(1) or settings_match.group(2) or ""
            )
        _register(api_key, club_id=club_id)

    for js_pattern in (_RESERVI_JS_SET_ATTR_RE, _RESERVI_JS_DATASET_RE):
        for js_match in js_pattern.finditer(active_html):
            api_key = js_match.group(1)
            window_start = max(0, js_match.start() - 400)
            window_end = min(len(active_html), js_match.end() + 1500)
            snippet = active_html[window_start:window_end]
            club_id = ""
            for settings_pat in (
                _RESERVI_JS_SET_SETTINGS_RE,
                _RESERVI_JS_DATASET_SETTINGS_RE,
            ):
                s_match = settings_pat.search(snippet)
                if s_match:
                    club_id = _parse_reservi_settings_club_id(
                        s_match.group(1) or s_match.group(2) or ""
                    )
                    if club_id:
                        break
            _register(api_key, club_id=club_id)

    for attr_match in _RESERVI_DATA_ATTR_RE.finditer(active_html):
        _register(attr_match.group(1))

    for f1c_match in _FITNESS1C_CLUB_URL_RE.finditer(active_html):
        api_key = f1c_match.group(1)
        tail = html_lib.unescape(f1c_match.group(2) or "")
        club_id = ""
        if "?" in tail:
            qs = parse_qs(tail.split("?", 1)[1])
            if qs.get("club_id"):
                club_id = str(qs["club_id"][0]).strip()
        _register(api_key, club_id=club_id)

    if _RESERVI_SCRIPT_RE.search(active_html):
        for salon_match in _RESERVI_SALON_RE.finditer(active_html):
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


def _is_tennis_or_padel_link(url_part: str, link_text: str) -> bool:
    """Определить, относится ли ссылка явно к большому теннису или паделу."""
    combined = f"{url_part} {link_text}"
    if _TABLE_TENNIS_RE.search(combined):
        return False
    return bool(
        _TENNIS_PADEL_HREF_RE.search(url_part)
        or _TENNIS_PADEL_TEXT_RE.search(link_text)
    )


def _find_booking_subpage_urls(
    clean_html: str,
    base_url: str,
    *,
    max_links: int = 5,
) -> list[str]:
    """Найти наиболее вероятные внутренние страницы расписания/бронирования на том же домене."""
    parsed_base = urlparse(base_url)
    base_host = parsed_base.netloc.lower().removeprefix("www.")
    base_norm = base_url.rstrip("/")
    best_by_norm: dict[str, tuple[int, str]] = {}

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
        if norm_url == base_norm:
            continue
        if parsed.path.lower().endswith(_SKIP_STATIC_EXTS):
            continue

        link_text = re.sub(r"<[^>]+>", " ", raw_text).strip()
        url_part = f"{parsed.path}?{parsed.query}"
        is_tennis_padel = _is_tennis_or_padel_link(url_part, link_text)
        is_non_tennis = (not is_tennis_padel) and bool(
            _NON_TENNIS_SUBPAGE_RE.search(f"{url_part} {link_text}")
        )

        score = 0
        if _BOOKING_TEXT_KW_RE.search(link_text):
            score += 3
        if _BOOKING_HREF_KW_RE.search(url_part):
            score += 3
        if is_tennis_padel:
            score += 3
        elif (not is_non_tennis) and _COURT_PRIORITY_RE.search(
            f"{url_part} {link_text}"
        ):
            score += 2
        if is_non_tennis:
            score -= 4

        # Приоритет коротким путям вроде /rent, /schedule, /arenda, /timetable, /lk
        if score >= 3:
            depth = len([seg for seg in parsed.path.split("/") if seg])
            if depth <= 2:
                score += 1
            prev = best_by_norm.get(norm_url)
            if prev is None or score > prev[0]:
                best_by_norm[norm_url] = (score, full_url)

    scored = list(best_by_norm.values())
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
        for api_key, raw_cfg in reservi_widgets:
            reservi_cfg: dict[str, Any] = dict(raw_cfg)
            supported = True
            note = "1С:Фитнес / Reservi"
            if fetch_linked_widgets:
                if http is None:
                    http = requests.Session()
                    http.headers.update({"User-Agent": BROWSER_USER_AGENT})
                probe = probe_reservi_widget(
                    api_key,
                    club_id=str(reservi_cfg.get("club_id") or "") or None,
                    session=http,
                    timeout=timeout,
                )
                if probe is not None:
                    if not probe.ok:
                        supported = False
                        note = f"1С:Фитнес / Reservi ({probe.error_message})"
                    elif probe.total_rooms == 0:
                        supported = False
                        note = "1С:Фитнес / Reservi (виджет без раздела аренды кортов)"
                    elif probe.court_rooms == 0:
                        supported = False
                        note = (
                            "1С:Фитнес / Reservi "
                            "(среди площадок аренды нет теннисных/падел-кортов)"
                        )
                    else:
                        supported = True
                        if probe.exclude_keywords:
                            reservi_cfg["exclude_keywords"] = probe.exclude_keywords
                            note = (
                                f"1С:Фитнес / Reservi "
                                f"(кортов: {probe.court_rooms} из {probe.total_rooms} площадок)"
                            )
                        else:
                            note = (
                                f"1С:Фитнес / Reservi "
                                f"(площадок аренды: {probe.total_rooms})"
                            )
            _add(
                DetectedScheduleSource(
                    provider=str(CourtScheduleProvider.RESERVI),
                    external_id=api_key,
                    booking_url=page_url,
                    config=reservi_cfg,
                    supported=supported,
                    note=note,
                )
            )
    elif _RESERVI_SCRIPT_RE.search(_JS_LINE_COMMENT_RE.sub("", clean_html)):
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
        for club_uid, lunda_cfg in lunda_widgets:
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
                        if "sport_type" not in lunda_cfg:
                            lunda_cfg["sport_type"] = sports[0]
                        note = f"LundaPadel ({', '.join(sports)})"
            _add(
                DetectedScheduleSource(
                    provider=str(CourtScheduleProvider.LUNDAPADEL),
                    external_id=club_uid,
                    booking_url=page_url,
                    config=lunda_cfg,
                    supported=supported,
                    note=note,
                )
            )

    # 6. Go2Sport (iframe или ссылка go2sport.ru/clubs/<slug>/)
    direct_go2sport_block = extract_go2sport_club_id(clean_html)
    page_go2sport_match = _GO2SPORT_CLUB_URL_RE.search(page_url or "")
    page_go2sport_slug = (
        page_go2sport_match.group(1).strip().lower() if page_go2sport_match else ""
    )

    go2sport_slugs: list[str] = []
    seen_go2sport_slugs: set[str] = set()
    if page_go2sport_slug and page_go2sport_slug not in _GO2SPORT_NON_CLUB_SLUGS:
        go2sport_slugs.append(page_go2sport_slug)
    else:
        for g_match in _GO2SPORT_CLUB_URL_RE.finditer(clean_html or ""):
            slug = g_match.group(1).strip().lower()
            if (
                slug
                and slug not in _GO2SPORT_NON_CLUB_SLUGS
                and slug not in seen_go2sport_slugs
            ):
                seen_go2sport_slugs.add(slug)
                go2sport_slugs.append(slug)

    for slug in go2sport_slugs:
        booking_link = f"{GO2SPORT_BASE_URL}/clubs/{slug}/"
        club_id: str | None = None
        stype = 0
        if direct_go2sport_block and slug == page_go2sport_slug:
            club_id, stype = direct_go2sport_block

        if fetch_linked_widgets:
            if http is None:
                http = requests.Session()
                http.headers.update({"User-Agent": BROWSER_USER_AGENT})
            if club_id is None:
                try:
                    g_resp = http.get(f"{booking_link}?i=1", timeout=timeout)
                    if g_resp.ok:
                        extracted = extract_go2sport_club_id(g_resp.text)
                        if extracted:
                            club_id, stype = extracted
                except requests.RequestException as exc:
                    logger.warning(
                        "Не удалось загрузить виджет Go2Sport | slug={} err={}",
                        slug,
                        exc,
                    )

            if club_id:
                g_cfg: dict[str, Any] = {"club_slug": slug}
                if stype:
                    g_cfg["stype"] = stype
                supported = True
                note = "Go2Sport"
                g_probe = probe_go2sport_club(
                    club_id,
                    stype=stype,
                    session=http,
                    timeout=timeout,
                )
                if g_probe is not None:
                    ok, places_count, err_mess = g_probe
                    if not ok:
                        supported = False
                        note = f"Go2Sport ({err_mess})"
                    else:
                        supported = True
                        note = f"Go2Sport (площадок: {places_count})"
                _add(
                    DetectedScheduleSource(
                        provider=str(CourtScheduleProvider.GO2SPORT),
                        external_id=club_id,
                        booking_url=booking_link,
                        config=g_cfg,
                        supported=supported,
                        note=note,
                    )
                )
            else:
                _add(
                    DetectedScheduleSource(
                        provider=str(CourtScheduleProvider.GO2SPORT),
                        external_id=slug,
                        booking_url=booking_link,
                        config={"club_slug": slug},
                        supported=False,
                        note="Go2Sport (не удалось извлечь ID клуба)",
                    )
                )
        else:
            if club_id:
                g_cfg = {"club_slug": slug}
                if stype:
                    g_cfg["stype"] = stype
                _add(
                    DetectedScheduleSource(
                        provider=str(CourtScheduleProvider.GO2SPORT),
                        external_id=club_id,
                        booking_url=booking_link,
                        config=g_cfg,
                        supported=True,
                        note="Go2Sport",
                    )
                )
            else:
                _add(
                    DetectedScheduleSource(
                        provider=str(CourtScheduleProvider.GO2SPORT),
                        external_id=slug,
                        booking_url=booking_link,
                        config={"club_slug": slug},
                        supported=True,
                        note="Go2Sport (ID клуба подтянется при синхронизации)",
                    )
                )

    # 7. S3 Booking (виджет bookingApp / dynamic/command, напр. maks-arena.ru)
    if is_s3booking_html(clean_html):
        s3_services = extract_s3booking_services(clean_html)
        s3_court_services = {
            service_id: name
            for service_id, name in s3_services.items()
            if is_s3booking_court_service(name)
        }
        s3_parsed = urlparse(page_url or "")
        s3_origin = _extract_origin(page_url)
        s3_booking_path = s3_parsed.path or S3BOOKING_DEFAULT_BOOKING_PATH
        s3_site_id = extract_s3booking_site_id(clean_html)
        if not s3_site_id:
            s3_site_id = s3_parsed.netloc.lower().removeprefix("www.") or "s3booking"
        s3_cfg: dict[str, Any] = {
            "booking_path": s3_booking_path,
            "service_ids": list(s3_court_services.keys()),
            "service_labels": s3_court_services,
        }
        if s3_origin:
            s3_cfg["origin"] = s3_origin
        s3_booking_url = f"{s3_origin}{s3_booking_path}" if s3_origin else page_url
        if s3_court_services:
            s3_note = f"S3 Booking (кортов: {len(s3_court_services)})"
        else:
            s3_note = "S3 Booking (не найдены услуги тенниса/падела)"
        _add(
            DetectedScheduleSource(
                provider=str(CourtScheduleProvider.S3BOOKING),
                external_id=s3_site_id,
                booking_url=s3_booking_url,
                config=s3_cfg,
                supported=bool(s3_court_services),
                note=s3_note,
            )
        )

    # 8. Информационное определение пока неподдерживаемых популярных CRM (для отчёта аудита)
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

    found.sort(key=lambda item: (0 if item.supported else 1))
    return found


def detect_schedule_sources_for_url(
    url: str,
    *,
    session: requests.Session | None = None,
    timeout: int = DEFAULT_HTTP_TIMEOUT,
    follow_booking_links: bool = True,
    max_subpages: int = 5,
) -> list[DetectedScheduleSource]:
    """Скачать страницу по URL и определить виджеты онлайн-бронирования.

    Если на стартовой странице поддерживаемый виджет не найден, опционально
    проверяет до ``max_subpages`` внутренних ссылок с ключевыми словами
    бронирования/расписания/личного кабинета (например, ``/rent``, ``/schedule``,
    ``/arenda``, ``/lk``, ``/lichnij-kabinet``).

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
    # Для Go2Sport URL содержит только slug и требует загрузки страницы и проверки активности клуба.
    direct = detect_schedule_sources_from_html(
        "",
        page_url=cleaned,
        fetch_linked_widgets=False,
    )
    if direct and all(
        item.provider != str(CourtScheduleProvider.GO2SPORT) for item in direct
    ):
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
        found.sort(key=lambda item: (0 if item.supported else 1))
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
            if (
                item.external_id != "unknown"
                and (item.provider, "unknown") in seen_keys
            ):
                found = [
                    existing
                    for existing in found
                    if (existing.provider, existing.external_id)
                    != (item.provider, "unknown")
                ]
                seen_keys.discard((item.provider, "unknown"))
            key = (item.provider, item.external_id)
            if key not in seen_keys:
                seen_keys.add(key)
                found.append(item)
        if any(item.supported for item in found):
            break

    found.sort(key=lambda item: (0 if item.supported else 1))
    return found
