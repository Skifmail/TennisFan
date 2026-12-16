"""Адаптер онлайн-расписания FindSport (findsport.ru/playground/<id>)."""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import requests

from ..types import ProviderError, SlotData
from .base import (
    BaseScheduleProvider,
    compute_continuous_durations,
    iter_dates,
    matches_label_filters,
    to_decimal_price,
)

if TYPE_CHECKING:
    from apps.courts.models import CourtScheduleSource

FINDSPORT_BASE_URL = "https://findsport.ru"
_PLAYGROUND_VIEW_MARKER = "new pagesPlaygroundView("


def extract_findsport_view_payload(html: str) -> dict[str, Any]:
    """Извлечь JSON-конфигурацию из ``new pagesPlaygroundView({...})`` на странице FindSport.

    Используется подсчёт баланса фигурных скобок с учётом строковых литералов,
    чтобы не ломаться на спецсимволах внутри описаний площадок.

    Args:
        html: HTML-код страницы ``https://findsport.ru/playground/<id>``.

    Returns:
        dict[str, Any]: Распарсенный объект конфигурации площадки.

    Raises:
        ProviderError: Если блок конфигурации не найден или невалиден.
    """
    marker_idx = html.find(_PLAYGROUND_VIEW_MARKER)
    if marker_idx == -1:
        raise ProviderError("Не найден блок pagesPlaygroundView на странице FindSport.")
    start_idx = html.find("{", marker_idx + len(_PLAYGROUND_VIEW_MARKER))
    if start_idx == -1:
        raise ProviderError("Не найден JSON-объект в pagesPlaygroundView.")

    depth = 0
    in_string = False
    escaped = False
    end_idx = -1

    for idx in range(start_idx, len(html)):
        ch = html[idx]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end_idx = idx + 1
                break

    if end_idx == -1:
        raise ProviderError("Незавершённый JSON в pagesPlaygroundView FindSport.")
    try:
        payload = json.loads(html[start_idx:end_idx])
    except json.JSONDecodeError as exc:
        raise ProviderError(
            f"Ошибка разбора JSON pagesPlaygroundView FindSport: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise ProviderError("Неожиданный формат конфигурации FindSport.")
    return payload


def _findsport_weekday_bit(day: date) -> int:
    """Вернуть битовую маску дня недели в формате FindSport (Вс=1, Пн=2..Сб=64).

    Args:
        day: Календарная дата.

    Returns:
        int: Бит дня недели.
    """
    return 1 << ((day.weekday() + 1) % 7)


def _calculate_findsport_hourly_price(
    prices: list[dict[str, Any]],
    *,
    day: date,
    start_sec: int,
    schedule_finish_sec: int,
    full_weight: int,
    price_field: str = "outer",
) -> Decimal | None:
    """Рассчитать ориентировочную часовую цену слота по тарифной сетке FindSport.

    Args:
        prices: Массив тарифов из ``priceManagerData.prices``.
        day: Дата слота.
        start_sec: Начало слота в секундах от 00:00.
        schedule_finish_sec: Конец рабочего дня площадки в секундах.
        full_weight: Полный вес корта (обычно 12).
        price_field: Поле цены (``outer`` или ``inner``).

    Returns:
        Decimal | None: Цена за час в рублях либо None.
    """
    if not prices:
        return None
    day_iso = day.isoformat()
    weekday_bit = _findsport_weekday_bit(day)
    window_end = min(start_sec + 3600, schedule_finish_sec)
    if window_end <= start_sec:
        return None

    total_rub = Decimal("0")
    covered_sec = 0

    for rule in prices:
        if not isinstance(rule, dict):
            continue
        if rule.get("discount_id") is not None and rule.get("discount_date") != day_iso:
            continue
        rule_part = rule.get("part")
        if rule_part is not None and int(rule_part) != full_weight:
            continue
        weekdays_mask = int(rule.get("weekdays") or 0)
        if not (weekdays_mask & weekday_bit):
            continue
        season = rule.get("season")
        if isinstance(season, dict):
            p_start = str(season.get("periodStart") or "")
            p_finish = str(season.get("periodFinish") or "")
            if p_start and day_iso < p_start:
                continue
            if p_finish and day_iso >= p_finish:
                continue
        r_start = int(rule.get("start") or 0)
        r_finish = int(rule.get("finish") or 0)
        overlap_start = max(start_sec, r_start)
        overlap_end = min(window_end, r_finish)
        if overlap_end <= overlap_start:
            continue
        raw_rate = rule.get(price_field)
        if raw_rate is None:
            raw_rate = rule.get("outer") or rule.get("inner")
        rate = to_decimal_price(raw_rate)
        if rate is None:
            continue
        overlap_sec = overlap_end - overlap_start
        total_rub += rate * Decimal(overlap_sec) / Decimal(3600)
        covered_sec += overlap_sec

    if covered_sec <= 0 or total_rub <= 0:
        return None
    # Приводим к цене за полный час, если до закрытия клуба осталось < 60 мин.
    hourly = total_rub * Decimal(3600) / Decimal(covered_sec)
    return hourly.quantize(Decimal("0.01"))


class FindSportProvider(BaseScheduleProvider):
    """Провайдер расписания кортов на платформе FindSport."""

    provider_code = "findsport"

    def fetch_slots(
        self,
        source: CourtScheduleSource,
        date_from: date,
        date_to: date,
        *,
        session: requests.Session | None = None,
    ) -> list[SlotData]:
        """Загрузить свободные слоты площадки FindSport.

        Args:
            source: Источник с ``external_id`` = числовой ID площадки FindSport.
            date_from: Начальная дата диапазона.
            date_to: Конечная дата диапазона.
            session: Необязательная HTTP-сессия.

        Returns:
            list[SlotData]: Нормализованные свободные слоты.

        Raises:
            ProviderError: При сетевой ошибке или невалидном ответе FindSport.
        """
        playground_id = (source.external_id or "").strip()
        if not playground_id.isdigit():
            raise ProviderError(
                f"Некорректный FindSport playground_id: {playground_id!r}"
            )

        cfg: dict[str, Any] = source.config if isinstance(source.config, dict) else {}
        http = session or self.create_session()
        page_url = f"{FINDSPORT_BASE_URL}/playground/{playground_id}"

        try:
            page_resp = http.get(page_url, timeout=self.timeout)
            page_resp.raise_for_status()
        except requests.RequestException as exc:
            raise ProviderError(
                f"FindSport: ошибка загрузки страницы {page_url}: {exc}"
            ) from exc

        payload = extract_findsport_view_payload(page_resp.text)
        schedules = payload.get("schedules") or []
        basket_cfg = (payload.get("basket") or {}).get("config") or {}
        pm_data = payload.get("priceManagerData") or {}
        pm_pg = pm_data.get("playground") or {}
        prices = pm_data.get("prices") or []

        schedule_start = int(
            basket_cfg.get("schedule_start") or pm_pg.get("start") or 25200
        )
        schedule_finish = int(
            basket_cfg.get("schedule_finish") or pm_pg.get("finish") or 86400
        )
        step_sec = int(basket_cfg.get("step") or pm_pg.get("timeStep") or 1800)
        step_min = max(15, step_sec // 60)
        min_booking_sec = int(
            basket_cfg.get("min_booking_interval")
            or pm_pg.get("minBookingInterval")
            or 3600
        )
        min_booking_min = max(step_min, min_booking_sec // 60)
        full_weight = int(basket_cfg.get("weight") or 12)
        price_field = str(cfg.get("price_field") or "outer")

        include_ids = {str(x) for x in (cfg.get("include_schedule_ids") or [])}
        include_kw = cfg.get("include_keywords")
        exclude_kw = cfg.get("exclude_keywords")

        active_schedules: list[tuple[str, str]] = []
        for item in schedules:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            sid = str(item["id"])
            if include_ids and sid not in include_ids:
                continue
            raw_name = str(item.get("name") or "").strip()
            type_name = str(item.get("typeName") or "корт").strip()
            label = raw_name or type_name.capitalize()
            if not matches_label_filters(
                label,
                include_keywords=include_kw,
                exclude_keywords=exclude_kw,
            ):
                continue
            active_schedules.append((sid, label))

        if not active_schedules:
            return []

        # Загружаем занятость чанками по 7 дней (FindSport возвращает сразу неделю).
        booked_map: dict[str, dict[str, Any]] = {}
        chunk_start = date_from
        schedule_url = f"{FINDSPORT_BASE_URL}/playground/schedule/{playground_id}"
        while chunk_start <= date_to:
            try:
                sch_resp = http.get(
                    schedule_url,
                    params={"date": chunk_start.isoformat()},
                    headers={
                        "X-Requested-With": "XMLHttpRequest",
                        "Referer": page_url,
                    },
                    timeout=self.timeout,
                )
                sch_resp.raise_for_status()
                chunk_data = sch_resp.json()
            except (requests.RequestException, ValueError) as exc:
                raise ProviderError(
                    f"FindSport: ошибка загрузки расписания {schedule_url}: {exc}"
                ) from exc
            if isinstance(chunk_data, dict):
                booked_map.update(chunk_data)
            chunk_start += timedelta(days=7)

        result: list[SlotData] = []
        for day in iter_dates(date_from, date_to):
            day_iso = day.isoformat()
            day_booked = booked_map.get(day_iso)
            if not isinstance(day_booked, dict):
                day_booked = {}

            for sid, label in active_schedules:
                free_starts_min: list[int] = []
                for sec in range(schedule_start, schedule_finish, step_sec):
                    hours, rem = divmod(sec, 3600)
                    minutes = rem // 60
                    hhmm = f"{hours:02d}:{minutes:02d}"
                    booked_at_time = day_booked.get(hhmm)
                    used_weight = 0
                    if isinstance(booked_at_time, dict):
                        used_weight = int(booked_at_time.get(sid) or 0)
                    if used_weight < full_weight:
                        free_starts_min.append(sec // 60)

                durations = compute_continuous_durations(
                    free_starts_min,
                    step_minutes=step_min,
                )
                for start_min, max_dur in sorted(durations.items()):
                    if max_dur < min_booking_min:
                        continue
                    price = _calculate_findsport_hourly_price(
                        prices,
                        day=day,
                        start_sec=start_min * 60,
                        schedule_finish_sec=schedule_finish,
                        full_weight=full_weight,
                        price_field=price_field,
                    )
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
