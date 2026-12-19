"""Адаптер онлайн-расписания 1С:Фитнес / Reservi (reservi.ru/api-fit1c/json/v4/)."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import requests
from loguru import logger

from ..types import ProviderError, SlotData
from .base import (
    DEFAULT_HTTP_TIMEOUT,
    BaseScheduleProvider,
    compute_continuous_durations,
    iter_dates,
    matches_label_filters,
    parse_hhmm_to_minutes,
    to_decimal_price,
)

if TYPE_CHECKING:
    from apps.courts.models import CourtScheduleSource

RESERVI_API_URL = "https://reservi.ru/api-fit1c/json/v4/"
DEFAULT_MAX_ATTEMPTS = 2
DEFAULT_RETRY_DELAY_SECONDS = 0.4

_TENNIS_PADEL_ROOM_RE = re.compile(r"(?:теннис|tennis|падел|padel)", re.IGNORECASE)
_TABLE_TENNIS_MARKERS: tuple[str, ...] = ("настольн", "пинг-понг", "пинг понг")
_NON_TENNIS_ROOM_KEYWORDS: tuple[str, ...] = (
    "бадминтон",
    "настольн",
    "пинг-понг",
    "пинг понг",
    "единоборств",
    "бокс",
    "фитнес",
    "праздник",
    "футбол",
    "волейбол",
    "баскетбол",
    "сквош",
    "йог",
    "танц",
    "саун",
    "бассейн",
    "тренажер",
    "тренажёр",
    "массаж",
    "бильярд",
    "боулинг",
    "каток",
    "хоккей",
    "ледов",
    "детская комната",
)


@dataclass(frozen=True, slots=True)
class ReserviProbeResult:
    """Результат проверки виджета 1С:Фитнес / Reservi автодетектором.

    Attributes:
        ok: Доступна ли организация в API 1С:Фитнес.
        total_rooms: Всего площадок в разделе ``rental_rooms``.
        court_rooms: Сколько площадок осталось после отсева явно нетеннисных залов.
        exclude_keywords: Автоматически подобранные ``exclude_keywords`` для нетеннисных залов.
        error_message: Текст ошибки API, если ``ok=False``.
    """

    ok: bool
    total_rooms: int
    court_rooms: int
    exclude_keywords: list[str] = field(default_factory=list)
    error_message: str = ""


def infer_non_tennis_exclude_keywords(
    room_titles: Iterable[str],
) -> tuple[int, list[str]]:
    """Отделить корты от явно нетеннисных залов и подобрать ``exclude_keywords``.

    Используется для многопрофильных спорткомплексов на 1С:Фитнес (где рядом с
    «Корт №1..9» в ``rental_rooms`` лежат «Фитнес зал», «Зал единоборств»,
    «Зал бадминтона», «Зал настольного тенниса», «Комната для праздников»).

    Args:
        room_titles: Названия всех площадок аренды клуба.

    Returns:
        tuple[int, list[str]]: ``(количество_оставшихся_кортов, список_exclude_keywords)``.
    """
    titles = [str(t or "").strip() for t in room_titles]
    kept_lower: list[str] = []
    excluded_hits: list[str] = []

    for title in titles:
        low = title.lower()
        is_table_tennis = any(marker in low for marker in _TABLE_TENNIS_MARKERS)
        is_explicit_tennis_or_padel = bool(
            _TENNIS_PADEL_ROOM_RE.search(low) and not is_table_tennis
        )
        if is_explicit_tennis_or_padel:
            kept_lower.append(low)
            continue

        matched_kw = next(
            (kw for kw in _NON_TENNIS_ROOM_KEYWORDS if kw in low),
            None,
        )
        if matched_kw is not None:
            if matched_kw not in excluded_hits:
                excluded_hits.append(matched_kw)
        else:
            kept_lower.append(low)

    # Оставляем только те ключевые слова, которые гарантированно не зацепят ни один из кортов.
    safe_excludes = [
        kw for kw in excluded_hits if not any(kw in kept for kept in kept_lower)
    ]
    return len(kept_lower), safe_excludes


def _build_reservi_request(
    api_key: str,
    params: dict[str, Any],
) -> tuple[dict[str, str], dict[str, tuple[None, str]]]:
    """Сформировать заголовки и multipart-полезную нагрузку для API Reservi v4."""
    payload = {
        "method": "getPage",
        "params": params,
        "api_key": api_key,
        "token": "",
        "user_token": "",
        "token_master": "",
    }
    headers = {
        "Fit-api-key": api_key,
        "Fit-app-type": "schedule",
    }
    files = {
        "json": (None, json.dumps(payload, ensure_ascii=False)),
    }
    return headers, files


def _post_reservi_get_page(
    http: requests.Session,
    api_key: str,
    params: dict[str, Any],
    *,
    timeout: int = DEFAULT_HTTP_TIMEOUT,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    retry_delay: float = DEFAULT_RETRY_DELAY_SECONDS,
) -> dict[str, Any]:
    """Выполнить POST-запрос ``getPage`` к Reservi API с защитой от временных сбоев 1С.

    Args:
        http: Активная HTTP-сессия.
        api_key: UUID ключа виджета (``data-fit-salon-id`` / ``data-fit-apikey``).
        params: Словарь параметров метода ``getPage``.
        timeout: Таймаут запроса в секундах.
        max_attempts: Количество попыток при сетевом сбое или пустом ``page_data``.
        retry_delay: Пауза между попытками в секундах.

    Returns:
        dict[str, Any]: Полный JSON-ответ API с гарантированным dict в ``page_data``.

    Raises:
        ProviderError: Если API вернул ошибку или не отдал ``page_data``.
    """
    headers, files = _build_reservi_request(api_key, params)
    attempts = max(1, int(max_attempts))
    last_error = "неизвестная ошибка"

    for attempt in range(1, attempts + 1):
        try:
            resp = http.post(
                RESERVI_API_URL,
                files=files,
                headers=headers,
                timeout=timeout,
            )
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError) as exc:
            last_error = str(exc)
            if attempt < attempts:
                if retry_delay > 0:
                    time.sleep(retry_delay)
                continue
            raise ProviderError(
                f"Reservi: ошибка запроса к API ({api_key}): {last_error}"
            ) from exc

        if not isinstance(data, dict):
            last_error = f"неожиданный формат ответа: {type(data).__name__}"
            if attempt < attempts:
                if retry_delay > 0:
                    time.sleep(retry_delay)
                continue
            raise ProviderError(f"Reservi: {last_error}")

        if data.get("error"):
            mess = str(data.get("mess") or "").strip()
            if mess:
                raise ProviderError(f"Reservi: ошибка API ({mess})")
            last_error = "API вернул error=true без описания"
            if attempt < attempts:
                if retry_delay > 0:
                    time.sleep(retry_delay)
                continue
            raise ProviderError(f"Reservi: {last_error}")

        if isinstance(data.get("page_data"), dict):
            return data

        last_error = "в ответе API отсутствует page_data"
        if attempt < attempts:
            logger.debug(
                "Reservi: повтор запроса из-за пустого page_data | api_key={} attempt={}/{}",
                api_key,
                attempt,
                attempts,
            )
            if retry_delay > 0:
                time.sleep(retry_delay)
            continue

    raise ProviderError(f"Reservi: {last_error} ({api_key})")


def _iter_rental_rooms(raw_rooms: Any) -> list[tuple[str, dict[str, Any]]]:
    """Нормализовать список площадок ``rental_rooms`` (dict или list) в пары ``(room_id, room)``."""
    rooms: list[tuple[str, dict[str, Any]]] = []
    if isinstance(raw_rooms, dict):
        for key, value in raw_rooms.items():
            if not isinstance(value, dict):
                continue
            room_id = str(value.get("id") or key or "").strip()
            if room_id:
                rooms.append((room_id, value))
    elif isinstance(raw_rooms, list):
        for value in raw_rooms:
            if not isinstance(value, dict):
                continue
            room_id = str(value.get("id") or "").strip()
            if room_id:
                rooms.append((room_id, value))
    return rooms


def probe_reservi_widget(
    api_key: str,
    *,
    club_id: str | None = None,
    session: requests.Session | None = None,
    timeout: int = DEFAULT_HTTP_TIMEOUT,
) -> ReserviProbeResult | None:
    """Проверить активность организации Reservi, состав площадок и фильтр нетеннисных залов.

    Args:
        api_key: UUID ключа виджета Reservi.
        club_id: Необязательный UUID филиала (для сетей с несколькими клубами).
        session: Необязательная HTTP-сессия.
        timeout: Таймаут запроса в секундах.

    Returns:
        ReserviProbeResult | None: Результат проверки либо ``None`` при сетевом сбое.
    """
    cleaned_key = (api_key or "").strip()
    if not cleaned_key:
        return None
    http = session or requests.Session()
    params: dict[str, Any] = {"page": "schedule", "type": "rent"}
    if club_id:
        params["club_id"] = club_id.strip()
    headers, files = _build_reservi_request(cleaned_key, params)
    try:
        resp = http.post(
            RESERVI_API_URL,
            files=files,
            headers=headers,
            timeout=timeout,
        )
        if not resp.ok:
            return None
        data = resp.json()
    except (requests.RequestException, ValueError):
        return None

    if not isinstance(data, dict):
        return None
    if data.get("error"):
        mess = str(data.get("mess") or "ошибка 1С:Фитнес").strip()
        return ReserviProbeResult(
            ok=False,
            total_rooms=0,
            court_rooms=0,
            error_message=mess,
        )
    page_data = data.get("page_data")
    if not isinstance(page_data, dict):
        return None
    rooms = _iter_rental_rooms(page_data.get("rental_rooms"))
    titles = [str(room.get("title") or "").strip() for _, room in rooms]
    court_rooms, exclude_kw = infer_non_tennis_exclude_keywords(titles)
    return ReserviProbeResult(
        ok=True,
        total_rooms=len(rooms),
        court_rooms=court_rooms,
        exclude_keywords=exclude_kw,
    )


def probe_reservi_rental_rooms(
    api_key: str,
    *,
    club_id: str | None = None,
    session: requests.Session | None = None,
    timeout: int = DEFAULT_HTTP_TIMEOUT,
) -> tuple[bool, int, str] | None:
    """Проверить активность организации Reservi и наличие площадок аренды.

    Используется автодетектором, чтобы не подключать фитнес-клубы без раздела аренды
    и отключённые базы 1С.

    Args:
        api_key: UUID ключа виджета Reservi.
        club_id: Необязательный UUID филиала (для сетей с несколькими клубами).
        session: Необязательная HTTP-сессия.
        timeout: Таймаут запроса в секундах.

    Returns:
        tuple[bool, int, str] | None:
            - ``(True, rooms_count, "")`` — организация активна, найдено ``rooms_count`` площадок;
            - ``(False, 0, message)`` — API вернул явную ошибку (например, «Организация не активна»);
            - ``None`` — сетевая ошибка или нераспознанный ответ (статус не подтверждён).
    """
    result = probe_reservi_widget(
        api_key,
        club_id=club_id,
        session=session,
        timeout=timeout,
    )
    if result is None:
        return None
    if not result.ok:
        return False, 0, result.error_message
    return True, result.total_rooms, ""


def _iter_schedule_items(schedule_table: Any) -> Iterator[dict[str, Any]]:
    """Обойти вложенную структуру ``schedule_table`` и вернуть объекты слотов."""
    if isinstance(schedule_table, dict):
        weeks = list(schedule_table.values())
    elif isinstance(schedule_table, list):
        weeks = schedule_table
    else:
        return

    for week in weeks:
        hour_buckets = (
            list(week.values())
            if isinstance(week, dict)
            else week if isinstance(week, list) else []
        )
        for day_map in hour_buckets:
            day_buckets = (
                list(day_map.values())
                if isinstance(day_map, dict)
                else day_map if isinstance(day_map, list) else []
            )
            for cell_items in day_buckets:
                if isinstance(cell_items, dict):
                    yield cell_items
                elif isinstance(cell_items, list):
                    for item in cell_items:
                        if isinstance(item, dict):
                            yield item


def _parse_slot_date_and_minute(item: dict[str, Any]) -> tuple[date, int] | None:
    """Извлечь дату и минуту старта слота из элемента ``schedule_table``."""
    raw_dt = str(item.get("date_time") or "").strip()
    if len(raw_dt) < 10:
        return None
    try:
        slot_date = date.fromisoformat(raw_dt[:10])
    except ValueError:
        return None

    raw_time = str(item.get("time") or "").strip()
    start_min = parse_hhmm_to_minutes(raw_time)
    if start_min is None:
        start_min = parse_hhmm_to_minutes(raw_dt[10:])
    if start_min is None:
        return None
    return slot_date, start_min


def _parse_start_week_day(raw_value: Any) -> date | None:
    """Разобрать дату начала недели Reservi формата ``DD-MM-YYYY`` (или ``YYYY-MM-DD``)."""
    cleaned = str(raw_value or "").strip()
    if not cleaned:
        return None
    for fmt in ("%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(cleaned[:10], fmt).date()
        except ValueError:
            continue
    return None


def _infer_step_minutes(starts_minutes: list[int], default_step: int = 60) -> int:
    """Определить шаг сетки расписания по интервалам стартов слотов."""
    unique = sorted(set(starts_minutes))
    diffs = [b - a for a, b in zip(unique, unique[1:], strict=False) if b > a]
    if not diffs:
        return max(15, int(default_step))
    min_diff = min(diffs)
    if min_diff in (15, 30, 45, 60):
        return min_diff
    if min_diff < 30:
        return 15
    if min_diff < 60:
        return 30
    return max(15, int(default_step))


def _normalize_hourly_price(
    raw_price: Any,
    seance_length: int,
) -> Decimal | None:
    """Привести цену слота Reservi к цене за час (в рублях)."""
    price = to_decimal_price(raw_price)
    if price is None:
        return None
    if seance_length > 0 and seance_length != 60:
        return (price * Decimal(60) / Decimal(seance_length)).quantize(Decimal("0.01"))
    return price


def _resolve_club_id(
    cfg: dict[str, Any],
    data: dict[str, Any],
    page_data: dict[str, Any],
) -> str:
    """Определить UUID филиала из config, ``page_data.club`` или ``init.clubs``."""
    configured = str(cfg.get("club_id") or "").strip()
    if configured:
        return configured

    club_block = page_data.get("club")
    if isinstance(club_block, dict):
        cid = str(club_block.get("id") or "").strip()
        if cid:
            return cid

    init_block = data.get("init")
    if isinstance(init_block, dict):
        clubs = init_block.get("clubs")
        if isinstance(clubs, list):
            for club in clubs:
                if isinstance(club, dict) and club.get("current") and club.get("id"):
                    return str(club["id"]).strip()
            for club in clubs:
                if isinstance(club, dict) and club.get("id"):
                    return str(club["id"]).strip()
    return ""


class ReserviProvider(BaseScheduleProvider):
    """Провайдер расписания кортов для клубов на 1С:Фитнес / Reservi."""

    provider_code = "reservi"
    max_attempts = DEFAULT_MAX_ATTEMPTS
    retry_delay = DEFAULT_RETRY_DELAY_SECONDS

    def fetch_slots(
        self,
        source: CourtScheduleSource,
        date_from: date,
        date_to: date,
        *,
        session: requests.Session | None = None,
    ) -> list[SlotData]:
        """Загрузить свободные слоты аренды кортов из публичного API Reservi v4.

        Args:
            source: Конфигурация источника (``external_id`` = UUID ``api_key`` / ``salon_id``).
            date_from: Начальная дата диапазона (включительно).
            date_to: Конечная дата диапазона (включительно).
            session: Необязательная HTTP-сессия.

        Returns:
            list[SlotData]: Список свободных слотов по всем подходящим площадкам.

        Raises:
            ProviderError: При ошибке обращения к API Reservi или некорректном конфиге.
        """
        cfg: dict[str, Any] = source.config if isinstance(source.config, dict) else {}
        api_key = str(
            cfg.get("api_key") or cfg.get("salon_id") or source.external_id or ""
        ).strip()
        if not api_key:
            raise ProviderError("Reservi: не указан api_key / salon_id (external_id).")

        requested_dates = iter_dates(date_from, date_to)
        if not requested_dates:
            return []

        http = session or self.create_session()
        init_params: dict[str, Any] = {"page": "schedule", "type": "rent"}
        configured_club_id = str(cfg.get("club_id") or "").strip()
        if configured_club_id:
            init_params["club_id"] = configured_club_id

        init_data = _post_reservi_get_page(
            http,
            api_key,
            init_params,
            timeout=self.timeout,
            max_attempts=self.max_attempts,
            retry_delay=self.retry_delay,
        )
        init_page = init_data["page_data"]
        club_id = _resolve_club_id(cfg, init_data, init_page)
        all_rooms = _iter_rental_rooms(init_page.get("rental_rooms"))
        if not all_rooms:
            return []

        allowed_room_ids: set[str] | None = None
        if cfg.get("room_ids"):
            allowed_room_ids = {
                str(x).strip().lower() for x in cfg["room_ids"] if str(x).strip()
            }
        include_kw = cfg.get("include_keywords")
        exclude_kw = cfg.get("exclude_keywords")
        service_id = str(cfg.get("service_id") or "").strip()
        min_booking_min = max(15, int(cfg.get("min_booking_minutes") or 60))
        configured_step = (
            max(15, int(cfg["step_minutes"])) if cfg.get("step_minutes") else None
        )
        configured_price = to_decimal_price(cfg.get("price_per_hour"))
        use_room_price_fallback = bool(cfg.get("use_room_price_fallback", False))

        result: list[SlotData] = []

        for room_id, room in all_rooms:
            if allowed_room_ids is not None and room_id.lower() not in allowed_room_ids:
                continue
            room_title = (
                str(room.get("title") or "").strip() or f"Площадка {room_id[:8]}"
            )
            if not matches_label_filters(
                room_title,
                include_keywords=include_kw,
                exclude_keywords=exclude_kw,
            ):
                continue

            room_params: dict[str, Any] = {
                "page": "schedule",
                "type": "rent",
                "room_id": room_id,
            }
            if club_id:
                room_params["club_id"] = club_id
            if service_id:
                room_params["service_id"] = service_id

            room_data = _post_reservi_get_page(
                http,
                api_key,
                room_params,
                timeout=self.timeout,
                max_attempts=self.max_attempts,
                retry_delay=self.retry_delay,
            )
            room_page = room_data["page_data"]
            schedule_tables: list[Any] = [room_page.get("schedule_table")]

            # Если запрошенный диапазон выходит за пределы возвращённых недель,
            # добираем недостающие даты точечно через filter_day.
            week_start = _parse_start_week_day(room_page.get("start_week_day"))
            if week_start is not None:
                raw_table = room_page.get("schedule_table")
                table_weeks = len(raw_table) if isinstance(raw_table, list) else 0
                try:
                    declared_weeks = int(room_page.get("count_week") or 0)
                except (TypeError, ValueError):
                    declared_weeks = 0
                weeks_count = max(1, declared_weeks, table_weeks)
                week_end = week_start + timedelta(days=7 * weeks_count - 1)
                uncovered_days = [
                    day for day in requested_dates if day < week_start or day > week_end
                ]
                for extra_day in uncovered_days:
                    extra_params = {
                        **room_params,
                        "filter_day": extra_day.strftime("%d-%m-%Y"),
                    }
                    extra_data = _post_reservi_get_page(
                        http,
                        api_key,
                        extra_params,
                        timeout=self.timeout,
                        max_attempts=self.max_attempts,
                        retry_delay=self.retry_delay,
                    )
                    schedule_tables.append(
                        extra_data["page_data"].get("schedule_table")
                    )

            default_service_len = 60
            service_block = room_page.get("service")
            if isinstance(service_block, dict):
                try:
                    parsed_len = int(service_block.get("seance_length") or 0)
                    if parsed_len >= 15:
                        default_service_len = parsed_len
                except (TypeError, ValueError):
                    pass

            room_fallback_price = room.get("price") if use_room_price_fallback else None

            # Группируем свободные ячейки комнаты по дате и стартовой минуте.
            by_day: dict[date, dict[int, tuple[int, Decimal | None]]] = {}
            for table in schedule_tables:
                for item in _iter_schedule_items(table):
                    if bool(item.get("is_busy")):
                        continue
                    parsed = _parse_slot_date_and_minute(item)
                    if parsed is None:
                        continue
                    slot_date, start_min = parsed
                    if slot_date < date_from or slot_date > date_to:
                        continue

                    try:
                        seance_len = int(
                            item.get("seance_length") or default_service_len
                        )
                    except (TypeError, ValueError):
                        seance_len = default_service_len
                    seance_len = max(15, seance_len)

                    price = _normalize_hourly_price(item.get("price"), seance_len)
                    if price is None and room_fallback_price is not None:
                        price = _normalize_hourly_price(room_fallback_price, seance_len)
                    if price is None:
                        price = configured_price

                    day_slots = by_day.setdefault(slot_date, {})
                    existing = day_slots.get(start_min)
                    if existing is None:
                        day_slots[start_min] = (seance_len, price)
                    else:
                        prev_len, prev_price = existing
                        best_price = prev_price
                        if price is not None and (
                            best_price is None or price < best_price
                        ):
                            best_price = price
                        day_slots[start_min] = (max(prev_len, seance_len), best_price)

            for slot_date in sorted(by_day.keys()):
                day_slots = by_day[slot_date]
                starts = sorted(day_slots.keys())
                if not starts:
                    continue
                min_slot_len = min(length for length, _ in day_slots.values())
                step_min = configured_step or _infer_step_minutes(
                    starts, default_step=min_slot_len
                )
                durations = compute_continuous_durations(starts, step_minutes=step_min)
                for start_min in starts:
                    slot_len, slot_price = day_slots[start_min]
                    # Если шаг старта короче минимальной длительности сеанса (напр. 30 vs 60),
                    # последняя ячейка цепочки всё равно длится полный seance_length.
                    extra_tail = max(0, slot_len - step_min)
                    max_dur = durations[start_min] + extra_tail
                    if max_dur < min_booking_min:
                        continue
                    result.append(
                        SlotData(
                            date=slot_date,
                            start_minute=start_min,
                            duration_minutes=step_min,
                            max_duration_minutes=max_dur,
                            court_label=room_title,
                            price=slot_price,
                        )
                    )

        return result
