"""Адаптер онлайн-расписания сайтов на платформе S3 (виджет bookingApp / dynamic/command)."""

from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import requests

from ..types import ProviderError, SlotData
from .base import (
    BaseScheduleProvider,
    compute_continuous_durations,
    iter_dates,
    matches_label_filters,
    parse_hhmm_to_minutes,
    to_decimal_price,
)

if TYPE_CHECKING:
    from apps.courts.models import CourtScheduleSource

S3BOOKING_DEFAULT_BOOKING_PATH = "/bronirovanie"
S3BOOKING_COMMAND_PATH = "/-/x-api/v1/public/?method=dynamic/command"

_S3_BOOKING_MARKER_RE = re.compile(
    r"booking_assets/js/booking_extra\.js|class\s*=\s*['\"]bookingApp\b|bookingApp__track",
    re.IGNORECASE,
)
_S3_SERVICE_ITEM_RE = re.compile(
    r"<li\b[^>]*\bdata-service-id\s*=\s*['\"](\d+)['\"][^>]*>(.*?)</li>",
    re.IGNORECASE | re.DOTALL,
)
_S3_SERVICE_TITLE_RE = re.compile(
    r"<span\b[^>]*class\s*=\s*['\"][^'\"]*\btitle\b[^'\"]*['\"][^>]*>(.*?)</span>",
    re.IGNORECASE | re.DOTALL,
)
_S3_SITE_VID_RE = re.compile(
    r"""["']?\bvid\b["']?\s*:\s*["']?(\d{5,12})""", re.IGNORECASE
)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_COURT_NAME_RE = re.compile(r"(теннис|падел|padel|court|корт)", re.IGNORECASE)
_PADEL_NAME_RE = re.compile(r"(падел|padel)", re.IGNORECASE)
_NON_COURT_NAME_RE = re.compile(
    r"(бадминтон|волейбол|настольн|пинг[- ]?понг|футбол|баскетбол|сквош|"
    r"единоборств|бокс|фитнес|танц|гимнаст|бассейн|хоккей|ледов)",
    re.IGNORECASE,
)
_S3_TIME_LIST_RE = re.compile(
    r"<ul\b[^>]*class\s*=\s*['\"][^'\"]*\bbook-list\b[^'\"]*['\"][^>]*>(.*?)</ul>",
    re.IGNORECASE | re.DOTALL,
)
_S3_SLOT_LI_RE = re.compile(r"<li\b([^>]*)>(.*?)</li>", re.IGNORECASE | re.DOTALL)
_DATA_TIME_RE = re.compile(r"""\bdata-time\s*=\s*['"]?(\d{1,2}:\d{2})""", re.IGNORECASE)
_DATA_STANDART_PRICE_RE = re.compile(
    r"""\bdata-standart-price\s*=\s*['"]?([\d.,]+)""",
    re.IGNORECASE,
)
_RANGE_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})\s*[-–—]\s*(\d{1,2}):(\d{2})")
_DISABLED_CLASS_RE = re.compile(
    r"""class\s*=\s*['"][^'"]*\bdisabled\b[^'"]*['"]""",
    re.IGNORECASE,
)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


@dataclass(frozen=True, slots=True)
class S3BookingSlot:
    """Распарсенная ячейка свободного времени из таблицы S3 Booking."""

    start_minute: int
    duration_minutes: int
    slot_price: Decimal | None


def _strip_tags(raw: str) -> str:
    """Очистить HTML-фрагмент от тегов и лишних пробелов."""
    text = html_lib.unescape(_TAG_RE.sub(" ", raw or ""))
    return _WS_RE.sub(" ", text).strip()


def is_s3booking_html(html: str) -> bool:
    """Определить, является ли HTML-код страницей бронирования S3 Booking.

    Args:
        html: HTML-код страницы.

    Returns:
        bool: True, если найдены маркеры виджета ``bookingApp``.
    """
    return bool(_S3_BOOKING_MARKER_RE.search(html or ""))


def extract_s3booking_services(html: str) -> dict[str, str]:
    """Извлечь услуги (корты/залы) из страницы бронирования S3 Booking.

    Args:
        html: HTML-код страницы ``/bronirovanie``.

    Returns:
        dict[str, str]: Словарь ``{service_id: название услуги}``.
    """
    services: dict[str, str] = {}
    for match in _S3_SERVICE_ITEM_RE.finditer(html or ""):
        service_id = match.group(1).strip()
        block = match.group(2)
        title_match = _S3_SERVICE_TITLE_RE.search(block)
        raw_name = title_match.group(1) if title_match else block
        name = _strip_tags(raw_name)
        if service_id and name and service_id not in services:
            services[service_id] = name
    return services


def extract_s3booking_site_id(html: str) -> str:
    """Извлечь числовой ``vid`` сайта из ``$ite.start(...)``.

    Args:
        html: HTML-код страницы сайта.

    Returns:
        str: Числовой ID сайта либо пустая строка.
    """
    match = _S3_SITE_VID_RE.search(html or "")
    return match.group(1) if match else ""


def is_s3booking_court_service(name: str) -> bool:
    """Определить, относится ли услуга к теннисному/падел-корту.

    Args:
        name: Название услуги из виджета бронирования.

    Returns:
        bool: True для кортов большого тенниса и падела.
    """
    cleaned = (name or "").strip()
    if not cleaned:
        return False
    if _NON_COURT_NAME_RE.search(cleaned):
        return False
    return bool(_COURT_NAME_RE.search(cleaned))


def s3booking_service_sport(name: str) -> str:
    """Определить вид спорта услуги S3 Booking по её названию.

    Args:
        name: Название услуги из виджета бронирования.

    Returns:
        str: ``padel`` для падел-кортов, ``tennis`` для большого тенниса,
        пустая строка для остальных услуг.
    """
    cleaned = (name or "").strip()
    if not cleaned:
        return ""
    if _PADEL_NAME_RE.search(cleaned):
        return "padel"
    if not is_s3booking_court_service(cleaned):
        return ""
    return "tennis"


def _resolve_court_venue_sport(source: CourtScheduleSource) -> str:
    """Получить вид спорта корта для фильтрации услуг S3 Booking."""
    raw = getattr(getattr(source, "court", None), "venue_sport", "") or ""
    if isinstance(raw, tuple):
        raw = raw[0] if raw else ""
    value = str(raw).strip().lower()
    return value or "tennis"


def _matches_venue_sport(label: str, venue_sport: str) -> bool:
    """Проверить, подходит ли услуга виду спорта карточки корта."""
    service_sport = s3booking_service_sport(label)
    if not service_sport:
        return True
    if venue_sport == "both":
        return True
    if venue_sport == "padel":
        return service_sport == "padel"
    return service_sport == "tennis"


def parse_s3booking_time_table(html: str) -> list[S3BookingSlot]:
    """Разобрать HTML-таблицу свободных слотов ``dt_time_table.tpl``.

    Args:
        html: HTML-фрагмент ответа API S3 Booking.

    Returns:
        list[S3BookingSlot]: Свободные слоты с ценой за саму ячейку.
    """
    active_html = _HTML_COMMENT_RE.sub("", html or "")
    list_match = _S3_TIME_LIST_RE.search(active_html)
    if not list_match:
        return []

    slots: list[S3BookingSlot] = []
    for attrs, body in _S3_SLOT_LI_RE.findall(list_match.group(1)):
        if _DISABLED_CLASS_RE.search(attrs):
            continue
        time_match = _DATA_TIME_RE.search(attrs)
        range_match = _RANGE_TIME_RE.search(_strip_tags(body))
        start_minute: int | None = None
        end_minute: int | None = None
        if time_match:
            start_minute = parse_hhmm_to_minutes(time_match.group(1))
        if range_match:
            start_hours = int(range_match.group(1))
            start_mins = int(range_match.group(2))
            end_hours = int(range_match.group(3))
            end_mins = int(range_match.group(4))
            range_start = start_hours * 60 + start_mins
            range_end = end_hours * 60 + end_mins
            if 0 <= range_start < 1440 and range_start < range_end <= 1440:
                if start_minute is None:
                    start_minute = range_start
                end_minute = range_end
        if start_minute is None or not 0 <= start_minute < 1440:
            continue
        duration = 30
        if end_minute is not None and end_minute > start_minute:
            duration = max(15, end_minute - start_minute)
        price_match = _DATA_STANDART_PRICE_RE.search(attrs)
        slot_price = (
            to_decimal_price(price_match.group(1).replace(",", "."))
            if price_match
            else None
        )
        slots.append(
            S3BookingSlot(
                start_minute=start_minute,
                duration_minutes=duration,
                slot_price=slot_price,
            )
        )
    return slots


def _extract_command_html(payload: object) -> str:
    """Достать HTML-фрагмент из ответа ``dynamic/command`` и поднять ошибки API."""
    if not isinstance(payload, dict):
        raise ProviderError("S3 Booking: неожиданный формат ответа API")
    if "result" not in payload:
        error = str(
            payload.get("error") or payload.get("message") or payload.get("html") or ""
        ).strip()
        raise ProviderError(
            f"S3 Booking: API вернул ответ без result{': ' + error if error else ''}"
        )
    result = payload.get("result")
    if not isinstance(result, dict):
        raise ProviderError("S3 Booking: некорректный result в ответе API")
    data = result.get("data")
    error_message = ""
    if isinstance(data, dict):
        status = str(data.get("status") or result.get("status") or "").lower()
        if status == "fail":
            error_message = str(data.get("msg") or "ошибка dynamic/command").strip()
        inner = data.get("data")
        if isinstance(inner, dict):
            raw_html = inner.get("data")
            if isinstance(raw_html, str):
                return raw_html
        if isinstance(inner, str) and inner:
            return inner
    if error_message:
        raise ProviderError(f"S3 Booking: ошибка API ({error_message})")
    return ""


class S3BookingProvider(BaseScheduleProvider):
    """Провайдер расписания кортов на платформе S3 Booking (сайты на S3, напр. maks-arena.ru)."""

    provider_code = "s3booking"

    def _resolve_origin_and_booking_url(
        self,
        source: CourtScheduleSource,
        cfg: dict[str, Any],
    ) -> tuple[str, str]:
        """Определить origin сайта и URL страницы бронирования."""
        origin = str(cfg.get("origin") or "").strip().rstrip("/")
        booking_url = str(getattr(source, "booking_url", "") or "").strip()
        if not origin:
            for candidate in (
                booking_url,
                getattr(getattr(source, "court", None), "website", "") or "",
            ):
                parsed = urlparse(str(candidate or "").strip())
                if parsed.scheme in ("http", "https") and parsed.netloc:
                    origin = f"{parsed.scheme}://{parsed.netloc}"
                    break
        if not origin:
            raise ProviderError(
                "S3 Booking: не удалось определить адрес сайта (укажите booking_url или config.origin)"
            )
        if not booking_url:
            booking_path = str(
                cfg.get("booking_path") or S3BOOKING_DEFAULT_BOOKING_PATH
            ).strip()
            if booking_path and not booking_path.startswith("/"):
                booking_path = f"/{booking_path}"
            booking_url = f"{origin}{booking_path or S3BOOKING_DEFAULT_BOOKING_PATH}"
        return origin, booking_url

    def _fetch_booking_services(
        self,
        http: requests.Session,
        booking_url: str,
    ) -> dict[str, str]:
        """Загрузить страницу бронирования и извлечь список услуг."""
        try:
            resp = http.get(booking_url, timeout=self.timeout)
            resp.raise_for_status()
        except requests.RequestException as exc:
            raise ProviderError(
                f"S3 Booking: не удалось загрузить страницу бронирования {booking_url}: {exc}"
            ) from exc
        return extract_s3booking_services(resp.text)

    def _resolve_services(
        self,
        source: CourtScheduleSource,
        cfg: dict[str, Any],
        http: requests.Session,
        booking_url: str,
    ) -> list[tuple[str, str]]:
        """Определить список услуг (кортов), которые нужно опрашивать."""
        raw_ids = cfg.get("service_ids")
        if isinstance(raw_ids, str):
            service_ids = [part.strip() for part in raw_ids.split(",") if part.strip()]
        elif isinstance(raw_ids, (list, tuple)):
            service_ids = [str(part).strip() for part in raw_ids if str(part).strip()]
        else:
            service_ids = []

        raw_labels = cfg.get("service_labels")
        labels = (
            {str(key): str(value) for key, value in raw_labels.items()}
            if isinstance(raw_labels, dict)
            else {}
        )
        page_services: dict[str, str] = {}
        candidates: list[tuple[str, str]] = []

        if service_ids:
            if any(service_id not in labels for service_id in service_ids):
                try:
                    page_services = self._fetch_booking_services(http, booking_url)
                except ProviderError:
                    page_services = {}
            candidates = [
                (
                    service_id,
                    labels.get(service_id)
                    or page_services.get(service_id)
                    or f"Корт {service_id}",
                )
                for service_id in service_ids
            ]
        else:
            page_services = self._fetch_booking_services(http, booking_url)
            candidates = [
                (service_id, name)
                for service_id, name in page_services.items()
                if is_s3booking_court_service(name)
            ]

        include_kw = cfg.get("include_keywords")
        exclude_kw = cfg.get("exclude_keywords")
        venue_sport = _resolve_court_venue_sport(source)
        selected: list[tuple[str, str]] = []
        for service_id, name in candidates:
            if not matches_label_filters(
                name,
                include_keywords=include_kw,
                exclude_keywords=exclude_kw,
            ):
                continue
            if not _matches_venue_sport(name, venue_sport):
                continue
            selected.append((service_id, name))
        return selected

    def _fetch_day_html(
        self,
        http: requests.Session,
        origin: str,
        booking_url: str,
        *,
        day: date,
        service_id: str,
    ) -> str:
        """Запросить HTML-таблицу свободных слотов услуги на дату."""
        endpoint = f"{origin}{S3BOOKING_COMMAND_PATH}"
        headers = {
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": origin,
            "Referer": booking_url,
        }
        form_data = {
            "alias": "dt_time_table",
            "data[params][dt_event_date]": day.isoformat(),
            "data[params][dt_services]": service_id,
            "data[params][dt_service]": service_id,
            "data[params][template]": "dt_time_table.tpl",
        }
        try:
            resp = http.post(
                endpoint,
                data=form_data,
                headers=headers,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
        except (requests.RequestException, ValueError) as exc:
            raise ProviderError(
                "S3 Booking: ошибка запроса расписания "
                f"(service={service_id}, date={day.isoformat()}): {exc}"
            ) from exc
        return _extract_command_html(payload)

    def fetch_slots(
        self,
        source: CourtScheduleSource,
        date_from: date,
        date_to: date,
        *,
        session: requests.Session | None = None,
    ) -> list[SlotData]:
        """Загрузить свободные слоты кортов из виджета бронирования S3 Booking.

        Args:
            source: Конфигурация источника (``external_id`` = ID сайта ``vid``).
            date_from: Начальная дата диапазона (включительно).
            date_to: Конечная дата диапазона (включительно).
            session: Необязательная HTTP-сессия.

        Returns:
            list[SlotData]: Нормализованные свободные слоты.

        Raises:
            ProviderError: При ошибке обращения к API S3 Booking.
        """
        days = iter_dates(date_from, date_to)
        if not days:
            return []
        cfg: dict[str, Any] = source.config if isinstance(source.config, dict) else {}
        http = session or self.create_session()
        origin, booking_url = self._resolve_origin_and_booking_url(source, cfg)
        services = self._resolve_services(source, cfg, http, booking_url)
        if not services:
            return []

        min_booking_min = max(15, int(cfg.get("min_booking_minutes") or 30))
        configured_price = to_decimal_price(cfg.get("price_per_hour"))
        configured_step = (
            max(15, int(cfg["step_minutes"])) if cfg.get("step_minutes") else None
        )

        result: list[SlotData] = []
        for service_id, label in services:
            for day in days:
                page_html = self._fetch_day_html(
                    http,
                    origin,
                    booking_url,
                    day=day,
                    service_id=service_id,
                )
                parsed_slots = parse_s3booking_time_table(page_html)
                if not parsed_slots:
                    continue

                step_min = configured_step or min(
                    slot.duration_minutes for slot in parsed_slots
                )
                starts_map: dict[int, tuple[int, Decimal | None]] = {}
                for slot in parsed_slots:
                    hourly_price: Decimal | None = None
                    if slot.slot_price is not None:
                        hourly_price = (
                            slot.slot_price
                            * Decimal(60)
                            / Decimal(max(15, slot.duration_minutes))
                        ).quantize(Decimal("0.01"))
                    elif configured_price is not None:
                        hourly_price = configured_price
                    existing = starts_map.get(slot.start_minute)
                    if existing is None:
                        starts_map[slot.start_minute] = (
                            slot.duration_minutes,
                            hourly_price,
                        )
                    else:
                        prev_dur, prev_price = existing
                        best_price = prev_price
                        if hourly_price is not None and (
                            best_price is None or hourly_price < best_price
                        ):
                            best_price = hourly_price
                        starts_map[slot.start_minute] = (
                            max(prev_dur, slot.duration_minutes),
                            best_price,
                        )

                starts = sorted(starts_map.keys())
                durations = compute_continuous_durations(
                    starts,
                    step_minutes=step_min,
                )
                for start_min in starts:
                    slot_dur, price = starts_map[start_min]
                    max_dur = max(durations.get(start_min, step_min), slot_dur)
                    if max_dur < min_booking_min:
                        continue
                    result.append(
                        SlotData(
                            date=day,
                            start_minute=start_min,
                            duration_minutes=step_min,
                            max_duration_minutes=max_dur,
                            court_label=label,
                            price=price,
                        )
                    )
        return result
