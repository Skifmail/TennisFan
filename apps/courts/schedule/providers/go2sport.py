"""Адаптер онлайн-расписания Go2Sport (go2sport.ru/clubs/courts-prices/)."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_FLOOR, Decimal
from typing import TYPE_CHECKING, Any

import requests

from ..types import ProviderError, SlotData
from .base import (
    DEFAULT_HTTP_TIMEOUT,
    BaseScheduleProvider,
    compute_continuous_durations,
    iter_dates,
    matches_label_filters,
    to_decimal_price,
)

if TYPE_CHECKING:
    from apps.courts.models import CourtScheduleSource

GO2SPORT_BASE_URL = "https://go2sport.ru"
GO2SPORT_COURTS_PRICES_URL = f"{GO2SPORT_BASE_URL}/clubs/courts-prices/"

_CLUB_BLOCK_TAG_RE = re.compile(
    r"<(?:div|section)\b[^>]*\bid\s*=\s*['\"]club-block['\"][^>]*>",
    re.IGNORECASE | re.DOTALL,
)
_DATA_ID_RE = re.compile(r"\bdata-id\s*=\s*['\"](\d+)['\"]", re.IGNORECASE)
_DATA_STYPE_RE = re.compile(r"\bdata-stype\s*=\s*['\"](\d+)['\"]", re.IGNORECASE)
_CLUB_SLUG_RE = re.compile(
    r"https?://(?:www\.)?go2sport\.ru/clubs/([a-z0-9_-]+)",
    re.IGNORECASE,
)


def extract_go2sport_club_id(html: str) -> tuple[str, int] | None:
    """Извлечь числовой ``club_id`` и ``stype`` из блока ``#club-block`` на странице Go2Sport.

    Args:
        html: HTML-код страницы клуба или iframe ``https://go2sport.ru/clubs/<slug>/?i=1``.

    Returns:
        tuple[str, int] | None: Пара ``(club_id, stype)`` либо ``None``.
    """
    tag_match = _CLUB_BLOCK_TAG_RE.search(html or "")
    if not tag_match:
        return None
    tag = tag_match.group(0)
    id_match = _DATA_ID_RE.search(tag)
    if not id_match:
        return None
    stype_match = _DATA_STYPE_RE.search(tag)
    stype = int(stype_match.group(1)) if stype_match else 0
    return id_match.group(1), stype


def _parse_bool_flag(raw: Any, default: bool = True) -> bool:
    """Разобрать булевый флаг Go2Sport (строки ``"true"``/``"false"`` или bool/int)."""
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    cleaned = str(raw).strip().lower()
    if cleaned in ("false", "0", "no", ""):
        return False
    if cleaned in ("true", "1", "yes"):
        return True
    return default


def _matches_days_type(days_type: int, date_w: int) -> bool:
    """Проверить, подходит ли правило тарифа Go2Sport (``days_type``) для дня недели ``date_w``.

    В API Go2Sport ``date_w`` совпадает с JS ``Date.getDay()``: 0=Вс, 1=Пн..6=Сб.
    """
    if days_type == 0:
        return 0 < date_w < 6
    if days_type == 1:
        return date_w == 6
    if days_type == 2:
        return date_w == 0
    if days_type == 3:
        return date_w == 5
    if days_type == 4:
        return date_w in (0, 6)
    if days_type == 5:
        return True
    if days_type == 6:
        return date_w == 1
    if days_type == 7:
        return date_w == 2
    if days_type == 8:
        return date_w == 3
    if days_type == 9:
        return date_w == 4
    return False


def _rule_applies_to_date(rule: dict[str, Any], dt_ts: int) -> bool:
    """Проверить, попадает ли UTC-полночь даты ``dt_ts`` в диапазон действия тарифа."""
    try:
        dt_from = int(rule.get("dt_from") or 0)
        dt_to = int(rule.get("dt_to") or 0)
    except (TypeError, ValueError):
        return False
    return (dt_from == 0 and dt_to == 0) or (dt_from <= dt_ts <= dt_to)


def _apply_sale_price_offer(
    hourly_price: Decimal,
    offers: list[dict[str, Any]],
    *,
    court_id: int,
    time_sec: int,
) -> Decimal:
    """Применить первую подходящую акцию ``sale_price_offers`` к часовой цене слота."""
    cid_str = str(court_id)
    for offer in offers:
        if not isinstance(offer, dict):
            continue
        raw_ids = offer.get("court_ids")
        if not isinstance(raw_ids, list) or cid_str not in [str(x) for x in raw_ids]:
            continue
        try:
            o_from = int(offer.get("time_from") or 0)
            o_to = int(offer.get("time_to") or 0)
        except (TypeError, ValueError):
            continue
        if not (o_from <= time_sec < o_to):
            continue
        sale_val = to_decimal_price(offer.get("sale"))
        if sale_val is None or sale_val <= 0:
            continue
        if _parse_bool_flag(offer.get("is_percent"), default=False):
            discount = (hourly_price * sale_val / Decimal(100)).quantize(
                Decimal("1"), rounding=ROUND_FLOOR
            )
            return max(
                Decimal("0.00"), (hourly_price - discount).quantize(Decimal("0.01"))
            )
        span_sec = max(1800, o_to - o_from)
        hourly_discount = sale_val * Decimal(3600) / Decimal(span_sec)
        return max(
            Decimal("0.00"),
            (hourly_price - hourly_discount).quantize(Decimal("0.01")),
        )
    return hourly_price


def _is_rental_place(place: dict[str, Any]) -> bool:
    """Проверить, что площадка Go2Sport сдаётся в аренду (а не билетный сеанс ``seance``)."""
    sale_type = str(place.get("sale_type") or "").strip().lower()
    return sale_type != "seance"


def _fetch_go2sport_day_payload(
    http: requests.Session,
    *,
    club_id: str,
    day: date,
    stype: int = 0,
    timeout: int = DEFAULT_HTTP_TIMEOUT,
) -> dict[str, Any]:
    """Загрузить JSON-ответ ``/clubs/courts-prices/`` Go2Sport за конкретную дату."""
    try:
        resp = http.get(
            GO2SPORT_COURTS_PRICES_URL,
            params={
                "club_id": club_id,
                "date": day.isoformat(),
                "i": "false",
                "stype": str(stype),
            },
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Referer": f"{GO2SPORT_BASE_URL}/",
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise ProviderError(
            f"Go2Sport: ошибка запроса расписания (club_id={club_id}, date={day.isoformat()}): {exc}"
        ) from exc

    if not isinstance(payload, dict):
        raise ProviderError(
            f"Go2Sport: неожиданный формат ответа для club_id={club_id}: {type(payload).__name__}"
        )
    if payload.get("type") != "ok":
        err_msg = str(
            payload.get("message")
            or payload.get("error")
            or payload.get("type")
            or "ошибка API"
        ).strip()
        raise ProviderError(f"Go2Sport: ошибка API ({err_msg})")
    data = payload.get("data")
    return data if isinstance(data, dict) else {}


def probe_go2sport_club(
    club_id: str,
    *,
    stype: int = 0,
    session: requests.Session | None = None,
    timeout: int = DEFAULT_HTTP_TIMEOUT,
) -> tuple[bool, int, str] | None:
    """Проверить, активно ли онлайн-бронирование площадок у клуба на Go2Sport.

    Args:
        club_id: Числовой ID клуба на Go2Sport (``data-id`` из ``#club-block``).
        stype: Код вида спорта из ``data-stype`` (обычно ``0``).
        session: Необязательная HTTP-сессия.
        timeout: Таймаут запроса в секундах.

    Returns:
        tuple[bool, int, str] | None:
            - ``(True, places_count, "")`` — онлайн-бронирование активно;
            - ``(False, 0, message)`` — онлайн-бронирование отключено или API вернул ошибку;
            - ``None`` — сетевая ошибка (статус не подтверждён).
    """
    cleaned = (club_id or "").strip()
    if not cleaned.isdigit():
        return None
    http = session or requests.Session()
    probe_dates = (date.today() + timedelta(days=1), date.today())
    saw_ok_empty = False
    for probe_day in probe_dates:
        try:
            resp = http.get(
                GO2SPORT_COURTS_PRICES_URL,
                params={
                    "club_id": cleaned,
                    "date": probe_day.isoformat(),
                    "i": "false",
                    "stype": str(stype),
                },
                headers={"X-Requested-With": "XMLHttpRequest"},
                timeout=timeout,
            )
            if not resp.ok:
                return None
            payload = resp.json()
        except (requests.RequestException, ValueError):
            return None

        if not isinstance(payload, dict):
            return None
        if payload.get("type") != "ok":
            err_msg = str(
                payload.get("message") or payload.get("error") or "ошибка Go2Sport"
            ).strip()
            return False, 0, err_msg
        data = payload.get("data")
        if not isinstance(data, dict):
            return None
        places = [
            p
            for p in (data.get("places") or [])
            if isinstance(p, dict) and _is_rental_place(p)
        ]
        if places:
            return True, len(places), ""
        saw_ok_empty = True

    if saw_ok_empty:
        return False, 0, "онлайн-бронирование площадок в клубе отключено"
    return None


class Go2SportProvider(BaseScheduleProvider):
    """Провайдер расписания кортов на платформе Go2Sport (go2sport.ru)."""

    provider_code = "go2sport"

    def _resolve_club_id_and_stype(
        self,
        source: CourtScheduleSource,
        cfg: dict[str, Any],
        http: requests.Session,
    ) -> tuple[str, int]:
        """Определить числовой ``club_id`` и ``stype`` из источника или страницы Go2Sport."""
        raw_id = str(cfg.get("club_id") or source.external_id or "").strip()
        stype = int(cfg.get("stype") or 0)
        if raw_id.isdigit():
            return raw_id, stype

        slug = str(cfg.get("club_slug") or "").strip()
        if not slug:
            for candidate_url in (source.booking_url or "", raw_id):
                m = _CLUB_SLUG_RE.search(candidate_url)
                if m:
                    slug = m.group(1)
                    break
        if not slug and raw_id and "/" not in raw_id:
            slug = raw_id

        if slug:
            page_url = f"{GO2SPORT_BASE_URL}/clubs/{slug}/?i=1"
            try:
                resp = http.get(page_url, timeout=self.timeout)
                resp.raise_for_status()
            except requests.RequestException as exc:
                raise ProviderError(
                    f"Go2Sport: не удалось загрузить страницу клуба {page_url}: {exc}"
                ) from exc
            extracted = extract_go2sport_club_id(resp.text)
            if extracted:
                resolved_id, resolved_stype = extracted
                return resolved_id, int(cfg.get("stype", resolved_stype))

        raise ProviderError(
            f"Go2Sport: не удалось определить числовой club_id из external_id={raw_id!r}."
        )

    def fetch_slots(
        self,
        source: CourtScheduleSource,
        date_from: date,
        date_to: date,
        *,
        session: requests.Session | None = None,
    ) -> list[SlotData]:
        """Загрузить свободные слоты аренды кортов из публичного API Go2Sport.

        Args:
            source: Конфигурация источника (``external_id`` = числовой ``club_id``).
            date_from: Начальная дата диапазона (включительно).
            date_to: Конечная дата диапазона (включительно).
            session: Необязательная HTTP-сессия.

        Returns:
            list[SlotData]: Нормализованные свободные слоты.

        Raises:
            ProviderError: При ошибке запроса к Go2Sport или некорректной конфигурации.
        """
        days = iter_dates(date_from, date_to)
        if not days:
            return []

        cfg: dict[str, Any] = source.config if isinstance(source.config, dict) else {}
        http = session or self.create_session()
        club_id, stype = self._resolve_club_id_and_stype(source, cfg, http)

        include_ids = {str(x) for x in (cfg.get("include_place_ids") or [])}
        include_kw = cfg.get("include_keywords")
        exclude_kw = cfg.get("exclude_keywords")
        min_booking_min = max(15, int(cfg.get("min_booking_minutes") or 60))
        configured_price = to_decimal_price(cfg.get("price_per_hour"))

        result: list[SlotData] = []
        for day in days:
            data = _fetch_go2sport_day_payload(
                http,
                club_id=club_id,
                day=day,
                stype=stype,
                timeout=self.timeout,
            )
            places = data.get("places") or []
            if not isinstance(places, list) or not places:
                continue

            schedule = data.get("schedule") or {}
            try:
                sch_from = int(schedule.get("from") or 0)
                sch_to = int(schedule.get("to") or 0)
            except (TypeError, ValueError, AttributeError):
                continue
            if sch_from >= sch_to:
                continue

            raw_date_w = data.get("date_w")
            try:
                date_w = (
                    int(raw_date_w)
                    if raw_date_w is not None
                    else (day.weekday() + 1) % 7
                )
            except (TypeError, ValueError):
                date_w = (day.weekday() + 1) % 7

            dt_ts = int(
                datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp()
            )

            busy_by_court: dict[int, list[tuple[int, int]]] = {}
            for block_key in ("book", "group_trainings"):
                entries = data.get(block_key) or []
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    try:
                        cid = int(entry.get("court_id") or 0)
                        b_from = int(entry.get("time_from") or 0)
                        b_to = int(entry.get("time_to") or 0)
                    except (TypeError, ValueError):
                        continue
                    if cid > 0 and b_to > b_from:
                        busy_by_court.setdefault(cid, []).append((b_from, b_to))

            sale_offers = data.get("sale_price_offers")
            offers_list = sale_offers if isinstance(sale_offers, list) else []

            for place in places:
                if not isinstance(place, dict) or not _is_rental_place(place):
                    continue
                try:
                    court_id = int(place.get("id") or 0)
                except (TypeError, ValueError):
                    continue
                if court_id <= 0:
                    continue
                if include_ids and str(court_id) not in include_ids:
                    continue

                label = str(place.get("name") or "").strip() or f"Корт {court_id}"
                if not matches_label_filters(
                    label,
                    include_keywords=include_kw,
                    exclude_keywords=exclude_kw,
                ):
                    continue

                try:
                    interval_min = max(15, int(place.get("interval") or 30))
                except (TypeError, ValueError):
                    interval_min = 30
                step_sec = interval_min * 60

                raw_rules = place.get("prices")
                rules = (
                    [r for r in raw_rules if isinstance(r, dict)]
                    if isinstance(raw_rules, list)
                    else []
                )
                have_date_prices = any(
                    _rule_applies_to_date(rule, dt_ts) for rule in rules
                )
                if not have_date_prices and configured_price is None:
                    continue

                min_price = to_decimal_price(place.get("min_price"))
                busy_ranges = busy_by_court.get(court_id, [])

                free_price_by_min: dict[int, Decimal | None] = {}
                for time_sec in range(sch_from, sch_to, step_sec):
                    if any(b_from <= time_sec < b_to for b_from, b_to in busy_ranges):
                        continue

                    slot_price = (
                        min_price if min_price is not None else configured_price
                    )
                    is_active = True
                    for rule in rules:
                        if not _rule_applies_to_date(rule, dt_ts):
                            continue
                        try:
                            r_from = int(rule.get("time_from") or 0)
                            r_to = int(rule.get("time_to") or 0)
                            days_type = int(rule.get("days_type") or 0)
                        except (TypeError, ValueError):
                            continue
                        if not (r_from <= time_sec < r_to):
                            continue
                        if _matches_days_type(days_type, date_w):
                            parsed_price = to_decimal_price(rule.get("price"))
                            if parsed_price is not None:
                                slot_price = parsed_price
                            is_active = _parse_bool_flag(
                                rule.get("is_active"), default=True
                            )

                    if not is_active:
                        continue

                    if slot_price is not None and offers_list:
                        slot_price = _apply_sale_price_offer(
                            slot_price,
                            offers_list,
                            court_id=court_id,
                            time_sec=time_sec,
                        )
                    free_price_by_min[time_sec // 60] = slot_price

                durations = compute_continuous_durations(
                    sorted(free_price_by_min.keys()),
                    step_minutes=interval_min,
                )
                for start_min, max_dur in sorted(durations.items()):
                    if max_dur < min_booking_min:
                        continue
                    result.append(
                        SlotData(
                            date=day,
                            start_minute=start_min,
                            duration_minutes=interval_min,
                            max_duration_minutes=max_dur,
                            court_label=label,
                            price=free_price_by_min[start_min],
                        )
                    )

        return result
