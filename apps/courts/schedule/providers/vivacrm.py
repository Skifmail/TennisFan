"""Адаптер онлайн-расписания VivaCRM (api.vivacrm.ru)."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import requests

from ..types import ProviderError, SlotData
from .base import (
    BaseScheduleProvider,
    iter_dates,
    matches_label_filters,
    parse_hhmm_to_minutes,
    parse_iso_duration_minutes,
    to_decimal_price,
)

if TYPE_CHECKING:
    from apps.courts.models import CourtScheduleSource

VIVACRM_API_BASE = "https://api.vivacrm.ru"
_TENANT_KEY_RE = re.compile(r'"tenantKey"\s*:\s*"([^"]+)"')
_MASTER_SERVICE_ID_RE = re.compile(r'"masterServiceId"\s*:\s*"([^"]+)"')


def extract_vivacrm_widget_params(widget_js: str) -> tuple[str | None, str | None]:
    """Извлечь ``tenantKey`` и ``masterServiceId`` из JS-файла виджета VivaCRM.

    Args:
        widget_js: Исходный код виджета (например, с ``supadb.vivacrm.ru``).

    Returns:
        tuple[str | None, str | None]: Пара ``(tenant_key, master_service_id)``.
    """
    tenant_match = _TENANT_KEY_RE.search(widget_js)
    ms_match = _MASTER_SERVICE_ID_RE.search(widget_js)
    return (
        tenant_match.group(1).strip() if tenant_match else None,
        ms_match.group(1).strip() if ms_match else None,
    )


def _extract_origin(url: str) -> str:
    """Построить заголовок Origin из URL сайта клуба."""
    if not url:
        return "https://cabinet.vivacrm.ru"
    parsed = urlparse(url)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return "https://cabinet.vivacrm.ru"


def _extract_vivacrm_price(slot_obj: dict[str, Any]) -> Decimal | None:
    """Достать цену из объекта слота VivaCRM."""
    price_block = slot_obj.get("price")
    if isinstance(price_block, dict):
        for key in ("from", "to", "value", "amount"):
            val = to_decimal_price(price_block.get(key))
            if val is not None:
                return val
    return to_decimal_price(price_block)


class VivaCrmProvider(BaseScheduleProvider):
    """Провайдер расписания кортов для клубов на VivaCRM."""

    provider_code = "vivacrm"

    def _resolve_credentials(
        self,
        source: CourtScheduleSource,
        cfg: dict[str, Any],
        http: requests.Session,
    ) -> tuple[str, str]:
        """Определить tenantKey и masterServiceId из источника или JS виджета.

        Args:
            source: Конфигурация источника.
            cfg: Словарь ``source.config``.
            http: Активная HTTP-сессия.

        Returns:
            tuple[str, str]: ``(tenant_key, master_service_id)``.

        Raises:
            ProviderError: Если параметры не заданы и не могут быть извлечены.
        """
        tenant_key = str(cfg.get("tenant_key") or "").strip()
        master_service_id = str(cfg.get("master_service_id") or "").strip()
        raw_external = (source.external_id or "").strip()
        widget_url = str(cfg.get("widget_url") or "").strip()

        if not widget_url and raw_external.startswith(("http://", "https://")):
            widget_url = raw_external
        elif not tenant_key and raw_external:
            if ":" in raw_external and not raw_external.startswith("http"):
                parts = raw_external.split(":", 1)
                tenant_key = parts[0].strip()
                if not master_service_id:
                    master_service_id = parts[1].strip()
            else:
                tenant_key = raw_external

        if (not tenant_key or not master_service_id) and widget_url:
            try:
                resp = http.get(widget_url, timeout=self.timeout)
                resp.raise_for_status()
            except requests.RequestException as exc:
                raise ProviderError(
                    f"VivaCRM: ошибка загрузки виджета {widget_url}: {exc}"
                ) from exc
            parsed_tenant, parsed_ms = extract_vivacrm_widget_params(resp.text)
            tenant_key = tenant_key or (parsed_tenant or "")
            master_service_id = master_service_id or (parsed_ms or "")

        if not tenant_key or not master_service_id:
            raise ProviderError(
                "VivaCRM требует tenantKey (external_id) и master_service_id "
                "(либо widget_url в config)."
            )
        return tenant_key, master_service_id

    def fetch_slots(
        self,
        source: CourtScheduleSource,
        date_from: date,
        date_to: date,
        *,
        session: requests.Session | None = None,
    ) -> list[SlotData]:
        """Загрузить свободные слоты из публичного API виджета VivaCRM.

        Args:
            source: Конфигурация источника VivaCRM.
            date_from: Начальная дата диапазона.
            date_to: Конечная дата диапазона.
            session: Необязательная HTTP-сессия.

        Returns:
            list[SlotData]: Список свободных слотов.

        Raises:
            ProviderError: При ошибке запроса или конфигурации VivaCRM.
        """
        cfg: dict[str, Any] = source.config if isinstance(source.config, dict) else {}
        http = session or self.create_session()
        tenant_key, master_service_id = self._resolve_credentials(source, cfg, http)

        origin = _extract_origin(
            str(
                cfg.get("origin") or source.booking_url or source.court.website or ""
            ).strip()
        )
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": origin,
            "Referer": f"{origin}/",
        }
        api_base = (
            f"{VIVACRM_API_BASE}/end-user/api/v1/{tenant_key}"
            f"/products/master-services/{master_service_id}"
        )

        # 1. Получаем студию (или список студий).
        studio_ids: list[str] = []
        if cfg.get("studio_ids"):
            studio_ids = [str(x).strip() for x in cfg["studio_ids"] if str(x).strip()]
        elif cfg.get("studio_id"):
            studio_ids = [str(cfg["studio_id"]).strip()]
        else:
            try:
                stu_resp = http.get(
                    f"{api_base}/studios", headers=headers, timeout=self.timeout
                )
                stu_resp.raise_for_status()
                stu_data = stu_resp.json()
            except (requests.RequestException, ValueError) as exc:
                raise ProviderError(
                    f"VivaCRM: ошибка загрузки studios для {tenant_key}: {exc}"
                ) from exc
            studios_list = (
                stu_data if isinstance(stu_data, list) else stu_data.get("studios", [])
            )
            for item in studios_list:
                if isinstance(item, dict) and item.get("id"):
                    studio_ids.append(str(item["id"]))
            # По умолчанию берём первую студию, если не включён опрос всех.
            if studio_ids and not cfg.get("all_studios"):
                studio_ids = studio_ids[:1]

        if not studio_ids:
            raise ProviderError(f"VivaCRM: не найдены студии для {tenant_key}.")

        # 2. Получаем subServiceIds (услуги аренды кортов).
        sub_service_ids: list[str] = []
        if cfg.get("sub_service_ids"):
            sub_service_ids = [
                str(x).strip() for x in cfg["sub_service_ids"] if str(x).strip()
            ]
        else:
            try:
                sub_resp = http.get(
                    f"{api_base}/subServices", headers=headers, timeout=self.timeout
                )
                sub_resp.raise_for_status()
                sub_data = sub_resp.json()
            except (requests.RequestException, ValueError) as exc:
                raise ProviderError(
                    f"VivaCRM: ошибка загрузки subServices для {tenant_key}: {exc}"
                ) from exc
            sub_include = cfg.get("sub_service_include_keywords")
            sub_exclude = cfg.get("sub_service_exclude_keywords")
            groups = sub_data if isinstance(sub_data, list) else []
            for group in groups:
                if not isinstance(group, dict):
                    continue
                for sub in group.get("subServices") or []:
                    if not isinstance(sub, dict) or not sub.get("id"):
                        continue
                    sub_name = str(sub.get("name") or "")
                    if not matches_label_filters(
                        sub_name,
                        include_keywords=sub_include,
                        exclude_keywords=sub_exclude,
                    ):
                        continue
                    sub_service_ids.append(str(sub["id"]))

        if not sub_service_ids:
            raise ProviderError(f"VivaCRM: не найдены subServices для {tenant_key}.")

        trainer_type = str(cfg.get("trainer_type") or "NO_TRAINER").strip()
        include_kw = cfg.get("include_keywords")
        exclude_kw = cfg.get("exclude_keywords")
        min_booking_min = int(cfg.get("min_booking_minutes") or 30)

        result: list[SlotData] = []
        for studio_id in studio_ids:
            for day in iter_dates(date_from, date_to):
                payload: dict[str, Any] = {
                    "studioId": studio_id,
                    "subServiceIds": sub_service_ids,
                    "date": day.isoformat(),
                    "trainers": {"type": trainer_type},
                }
                try:
                    ts_resp = http.post(
                        f"{api_base}/timeslots",
                        headers=headers,
                        json=payload,
                        timeout=self.timeout,
                    )
                    ts_resp.raise_for_status()
                    ts_data = ts_resp.json()
                except (requests.RequestException, ValueError) as exc:
                    raise ProviderError(
                        f"VivaCRM: ошибка загрузки timeslots ({day.isoformat()}): {exc}"
                    ) from exc

                by_trainer = (
                    ts_data.get("byTrainer") if isinstance(ts_data, dict) else {}
                )
                if not isinstance(by_trainer, dict):
                    continue
                for bucket in by_trainer.values():
                    if not isinstance(bucket, dict):
                        continue
                    slot_groups = bucket.get("slots") or []
                    for group in slot_groups:
                        items = group if isinstance(group, list) else [group]
                        for slot_obj in items:
                            if not isinstance(slot_obj, dict):
                                continue
                            start_min = parse_hhmm_to_minutes(
                                str(slot_obj.get("timeFrom") or "")
                            )
                            if start_min is None:
                                continue
                            end_min = parse_hhmm_to_minutes(
                                str(slot_obj.get("timeTo") or "")
                            )
                            step_min = (
                                end_min - start_min
                                if end_min is not None and end_min > start_min
                                else 30
                            )
                            avail_min = (
                                parse_iso_duration_minutes(
                                    slot_obj.get("availableDuration")
                                )
                                or step_min
                            )
                            if avail_min < min_booking_min:
                                continue
                            room_name = str(slot_obj.get("roomName") or "").strip()
                            if not matches_label_filters(
                                room_name,
                                include_keywords=include_kw,
                                exclude_keywords=exclude_kw,
                            ):
                                continue
                            result.append(
                                SlotData(
                                    date=day,
                                    start_minute=start_min,
                                    duration_minutes=step_min,
                                    max_duration_minutes=avail_min,
                                    court_label=room_name,
                                    price=_extract_vivacrm_price(slot_obj),
                                )
                            )
        return result
