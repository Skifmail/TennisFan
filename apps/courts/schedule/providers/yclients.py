"""Адаптер онлайн-расписания YCLIENTS (api.yclients.com)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import requests
from django.conf import settings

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

YCLIENTS_API_BASE = "https://api.yclients.com/api/v1"
DEFAULT_YCLIENTS_WIDGET_BEARER = "gtcwf654agufy25gsadh"


def _get_yclients_bearer_token(cfg: dict[str, Any]) -> str:
    """Получить Bearer-токен публичного виджета YCLIENTS."""
    token = (
        str(cfg.get("bearer_token") or "").strip()
        or str(getattr(settings, "YCLIENTS_WIDGET_BEARER_TOKEN", "") or "").strip()
        or DEFAULT_YCLIENTS_WIDGET_BEARER
    )
    if token.lower().startswith("bearer "):
        return token
    return f"Bearer {token}"


def _infer_step_minutes(starts_minutes: list[int], default_step: int = 30) -> int:
    """Определить шаг сетки расписания (30 или 60 мин) по интервалам стартов."""
    unique = sorted(set(starts_minutes))
    diffs = [b - a for a, b in zip(unique, unique[1:], strict=False) if b > a]
    if not diffs:
        return default_step
    min_diff = min(diffs)
    if min_diff <= 30:
        return 30
    if min_diff <= 60:
        return 60
    return default_step


class YclientsProvider(BaseScheduleProvider):
    """Провайдер расписания кортов на платформе YCLIENTS."""

    provider_code = "yclients"

    def _resolve_company_id(
        self,
        source: CourtScheduleSource,
        cfg: dict[str, Any],
        http: requests.Session,
        v2_headers: dict[str, str],
    ) -> int:
        """Определить ``company_id`` филиала YCLIENTS.

        Args:
            source: Конфигурация источника (``external_id`` = ID формы или филиала).
            cfg: Дополнительные параметры из ``source.config``.
            http: HTTP-сессия.
            v2_headers: Заголовки YCLIENTS v2 API.

        Returns:
            int: Числовой идентификатор филиала (location_id / company_id).

        Raises:
            ProviderError: Если ``company_id`` не удалось определить.
        """
        if cfg.get("company_id"):
            try:
                return int(cfg["company_id"])
            except (TypeError, ValueError) as exc:
                raise ProviderError(
                    f"YCLIENTS: некорректный company_id в config: {cfg['company_id']!r}"
                ) from exc

        raw_id = (source.external_id or "").strip()
        if not raw_id.isdigit():
            raise ProviderError(
                f"YCLIENTS: external_id должен быть числовым ID формы/филиала, получено {raw_id!r}"
            )
        if cfg.get("is_company_id"):
            return int(raw_id)

        try:
            resp = http.get(
                f"{YCLIENTS_API_BASE}/bookform/{raw_id}",
                headers=v2_headers,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
        except (requests.RequestException, ValueError) as exc:
            raise ProviderError(
                f"YCLIENTS: ошибка загрузки bookform/{raw_id}: {exc}"
            ) from exc

        company_id = (payload.get("data") or {}).get("company_id")
        if not company_id:
            raise ProviderError(
                f"YCLIENTS: bookform/{raw_id} не содержит company_id (укажите company_id в config)."
            )
        return int(company_id)

    def fetch_slots(
        self,
        source: CourtScheduleSource,
        date_from: date,
        date_to: date,
        *,
        session: requests.Session | None = None,
    ) -> list[SlotData]:
        """Загрузить свободные слоты кортов из публичного API YCLIENTS.

        Args:
            source: Источник YCLIENTS.
            date_from: Начальная дата диапазона.
            date_to: Конечная дата диапазона.
            session: Необязательная HTTP-сессия.

        Returns:
            list[SlotData]: Список свободных слотов.

        Raises:
            ProviderError: При ошибке обращения к YCLIENTS API.
        """
        cfg: dict[str, Any] = source.config if isinstance(source.config, dict) else {}
        http = session or self.create_session()
        auth_header = _get_yclients_bearer_token(cfg)
        v2_headers = {
            "Accept": "application/vnd.yclients.v2+json",
            "Authorization": auth_header,
        }
        jsonapi_headers = {
            "Accept": "application/vnd.api.v2+json",
            "Authorization": auth_header,
            "Content-Type": "application/json",
        }

        company_id = self._resolve_company_id(source, cfg, http, v2_headers)

        # 1. Получаем список кортов (в YCLIENTS корты моделируются как staff).
        try:
            staff_resp = http.get(
                f"{YCLIENTS_API_BASE}/book_staff/{company_id}",
                headers=v2_headers,
                timeout=self.timeout,
            )
            staff_resp.raise_for_status()
            staff_payload = staff_resp.json()
        except (requests.RequestException, ValueError) as exc:
            raise ProviderError(
                f"YCLIENTS: ошибка загрузки book_staff/{company_id}: {exc}"
            ) from exc

        staff_filter_ids = {int(x) for x in (cfg.get("staff_ids") or [])}
        include_kw = cfg.get("include_keywords")
        exclude_kw = cfg.get("exclude_keywords")

        courts_staff: list[tuple[int, str]] = []
        for item in staff_payload.get("data") or []:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            if item.get("bookable") is False:
                continue
            staff_id = int(item["id"])
            if staff_filter_ids and staff_id not in staff_filter_ids:
                continue
            name = str(item.get("name") or f"Корт {staff_id}").strip()
            if not matches_label_filters(
                name,
                include_keywords=include_kw,
                exclude_keywords=exclude_kw,
            ):
                continue
            courts_staff.append((staff_id, name))

        if not courts_staff:
            return []

        service_ids = [int(x) for x in (cfg.get("service_ids") or [])]
        configured_price: Decimal | None = to_decimal_price(cfg.get("price_per_hour"))
        min_booking_min = int(cfg.get("min_booking_minutes") or 60)
        requested_dates = {d.isoformat(): d for d in iter_dates(date_from, date_to)}

        result: list[SlotData] = []
        for staff_id, court_label in courts_staff:
            # 2. Узнаём даты, на которые вообще есть запись у этого корта.
            target_dates: list[date] = list(requested_dates.values())
            try:
                dates_resp = http.get(
                    f"{YCLIENTS_API_BASE}/book_dates/{company_id}",
                    params={"staff_id": staff_id},
                    headers=v2_headers,
                    timeout=self.timeout,
                )
                if dates_resp.ok:
                    dates_data = (dates_resp.json().get("data") or {}).get(
                        "booking_dates"
                    )
                    if isinstance(dates_data, list):
                        available_set = {str(x) for x in dates_data}
                        target_dates = [
                            day
                            for day_iso, day in requested_dates.items()
                            if day_iso in available_set
                        ]
            except (requests.RequestException, ValueError):
                # Не фатально: если book_dates не ответил, опросим весь диапазон.
                pass

            for day in target_dates:
                record: dict[str, Any] = {"staff_id": staff_id}
                if service_ids:
                    record["attendance_service_items"] = [
                        {"type": "service", "id": sid} for sid in service_ids
                    ]
                body: dict[str, Any] = {
                    "context": {"location_id": company_id},
                    "filter": {
                        "date": day.isoformat(),
                        "records": [record],
                    },
                }
                try:
                    ts_resp = http.post(
                        f"{YCLIENTS_API_BASE}/booking/search/timeslots",
                        headers=jsonapi_headers,
                        json=body,
                        timeout=self.timeout,
                    )
                    ts_resp.raise_for_status()
                    ts_payload = ts_resp.json()
                except (requests.RequestException, ValueError) as exc:
                    raise ProviderError(
                        f"YCLIENTS: ошибка search/timeslots (company={company_id}, "
                        f"staff={staff_id}, date={day.isoformat()}): {exc}"
                    ) from exc

                starts_min: list[int] = []
                for slot_item in ts_payload.get("data") or []:
                    if not isinstance(slot_item, dict):
                        continue
                    attrs = slot_item.get("attributes") or {}
                    if attrs.get("is_bookable") is False:
                        continue
                    raw_time = str(attrs.get("time") or attrs.get("datetime") or "")
                    start_min = parse_hhmm_to_minutes(raw_time)
                    if start_min is not None:
                        starts_min.append(start_min)

                if not starts_min:
                    continue
                step_min = int(
                    cfg.get("step_minutes") or _infer_step_minutes(starts_min)
                )
                durations = compute_continuous_durations(
                    starts_min,
                    step_minutes=step_min,
                )
                for start_min, max_dur in sorted(durations.items()):
                    if max_dur < min_booking_min:
                        continue
                    result.append(
                        SlotData(
                            date=day,
                            start_minute=start_min,
                            duration_minutes=step_min,
                            max_duration_minutes=max_dur,
                            court_label=court_label,
                            price=configured_price,
                        )
                    )
        return result
