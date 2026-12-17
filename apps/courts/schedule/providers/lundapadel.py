"""Адаптер онлайн-расписания LundaPadel (app.lundapadel.ru/api/booking2/*)."""

from __future__ import annotations

import hashlib
from datetime import date, datetime
from decimal import Decimal
from email.utils import formatdate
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

LUNDAPADEL_API_BASE = "https://app.lundapadel.ru/api"
LUNDAPADEL_WIDGET_ORIGIN = "https://app.lundapadel.ru"
LUNDAPADEL_WIDGET_REFERER = "https://app.lundapadel.ru/create-booking-web"
# Публичная клиентская соль из бандла виджета app.lundapadel.ru для подписи X-Date.
LUNDAPADEL_API_SALT = "e?((k+1),c?.(e)):k>0&&((k-1),c?.(e));"

DEFAULT_SPORT_TYPE = "TENNIS"
DEFAULT_DURATION_MINUTES = 60
DEFAULT_STEP_MINUTES = 30
# Максимум запросов к /booking2/offers на один день (экономим время и нагрузку на API).
DEFAULT_MAX_OFFER_PROBES_PER_DAY = 4


def _build_lunda_headers(x_date: str | None = None) -> dict[str, str]:
    """Сформировать заголовки запроса к публичному API виджета LundaPadel.

    Args:
        x_date: Необязательная UTC-строка даты (для детерминированных тестов).

    Returns:
        dict[str, str]: Заголовки ``X-Date``, ``X-Api-Token``, ``Origin`` и ``Referer``.
    """
    date_header = x_date or formatdate(usegmt=True)
    api_token = hashlib.sha256(
        f"{date_header}{LUNDAPADEL_API_SALT}".encode()
    ).hexdigest()
    return {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Date": date_header,
        "X-Api-Token": api_token,
        "Origin": LUNDAPADEL_WIDGET_ORIGIN,
        "Referer": LUNDAPADEL_WIDGET_REFERER,
    }


def _post_lunda(
    http: requests.Session,
    path: str,
    parameters: dict[str, Any],
    *,
    timeout: int = DEFAULT_HTTP_TIMEOUT,
) -> dict[str, Any]:
    """Выполнить POST-запрос к ``app.lundapadel.ru/api/...`` и вернуть ``result``.

    Args:
        http: Активная HTTP-сессия.
        path: Относительный путь эндпоинта (например, ``/booking2/available-slots``).
        parameters: Словарь ``parameters`` тела запроса.
        timeout: Таймаут запроса в секундах.

    Returns:
        dict[str, Any]: Объект ``result`` ответа API.

    Raises:
        ProviderError: При сетевой ошибке, HTTP-ошибке или ошибке в JSON.
    """
    url = f"{LUNDAPADEL_API_BASE}{path}"
    try:
        resp = http.post(
            url,
            json={"parameters": parameters},
            headers=_build_lunda_headers(),
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise ProviderError(f"LundaPadel: ошибка запроса к {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ProviderError(
            f"LundaPadel: неожиданный формат ответа {path}: {type(data).__name__}"
        )
    if data.get("errorType") or data.get("developerErrorMessage"):
        err_msg = str(
            data.get("userErrorMessage")
            or data.get("developerErrorMessage")
            or data.get("errorType")
        ).strip()
        raise ProviderError(f"LundaPadel: ошибка API {path} ({err_msg})")

    result = data.get("result")
    return result if isinstance(result, dict) else {}


def _infer_step_minutes(starts_minutes: list[int], default_step: int = 30) -> int:
    """Определить шаг сетки слотов LundaPadel (30 или 60 мин)."""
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


def _parse_slot_iso(raw_slot: Any) -> tuple[date, int] | None:
    """Разобрать ISO-строку слота LundaPadel (``YYYY-MM-DDTHH:MM:SS``)."""
    cleaned = str(raw_slot or "").strip()
    if len(cleaned) < 16:
        return None
    try:
        dt = datetime.fromisoformat(cleaned[:19])
    except ValueError:
        return None
    return dt.date(), dt.hour * 60 + dt.minute


def _closure_to_is_indoor(closure_type: Any) -> bool | None:
    """Преобразовать ``courtClosureType`` LundaPadel в признак крытого корта."""
    code = str(closure_type or "").strip().upper()
    if code == "INDOOR":
        return True
    if code == "OUTDOOR":
        return False
    return None


def _select_probe_indices(count: int, max_probes: int) -> list[int]:
    """Выбрать равномерно распределённые индексы слотов для опроса ``offers``."""
    if count <= 0 or max_probes <= 0:
        return []
    if count <= max_probes:
        return list(range(count))
    if max_probes == 1:
        return [0]
    step = (count - 1) / (max_probes - 1)
    return sorted({round(i * step) for i in range(max_probes)})


def probe_lundapadel_club(
    club_uid: str,
    *,
    session: requests.Session | None = None,
    timeout: int = DEFAULT_HTTP_TIMEOUT,
) -> tuple[bool, list[str], str] | None:
    """Проверить активность клуба в виджете LundaPadel через ``/booking2/form-config``.

    Args:
        club_uid: UUID клуба из ``preferredClubs``.
        session: Необязательная HTTP-сессия.
        timeout: Таймаут запроса в секундах.

    Returns:
        tuple[bool, list[str], str] | None:
            - ``(True, sport_types, "")`` — клуб активен, доступны виды спорта;
            - ``(False, [], message)`` — API вернул явную ошибку;
            - ``None`` — сетевая ошибка (статус не подтверждён).
    """
    cleaned = (club_uid or "").strip()
    if not cleaned:
        return None
    http = session or requests.Session()
    try:
        resp = http.post(
            f"{LUNDAPADEL_API_BASE}/booking2/form-config",
            json={
                "parameters": {
                    "system": "WIDGET",
                    "forGame": False,
                    "preferredClubs": [cleaned],
                }
            },
            headers=_build_lunda_headers(),
            timeout=timeout,
        )
        if not resp.ok:
            return None
        data = resp.json()
    except (requests.RequestException, ValueError):
        return None

    if not isinstance(data, dict):
        return None
    if data.get("errorType"):
        return False, [], str(data.get("userErrorMessage") or data.get("errorType"))
    result = data.get("result")
    if not isinstance(result, dict):
        return None
    sport_types_raw = result.get("sportTypes")
    sport_types = (
        [str(k).strip().upper() for k in sport_types_raw.keys() if str(k).strip()]
        if isinstance(sport_types_raw, dict)
        else []
    )
    return True, sport_types, ""


class LundaPadelProvider(BaseScheduleProvider):
    """Провайдер расписания кортов для клубов на платформе LundaPadel."""

    provider_code = "lundapadel"

    def fetch_slots(
        self,
        source: CourtScheduleSource,
        date_from: date,
        date_to: date,
        *,
        session: requests.Session | None = None,
    ) -> list[SlotData]:
        """Загрузить свободные слоты из публичного API виджета LundaPadel.

        Args:
            source: Конфигурация источника (``external_id`` = UUID клуба).
            date_from: Начальная дата диапазона (включительно).
            date_to: Конечная дата диапазона (включительно).
            session: Необязательная HTTP-сессия.

        Returns:
            list[SlotData]: Список свободных слотов клуба за запрошенный период.

        Raises:
            ProviderError: При ошибке API LundaPadel или отсутствии ``club_uid``.
        """
        cfg: dict[str, Any] = source.config if isinstance(source.config, dict) else {}
        club_uid = str(cfg.get("club_uid") or source.external_id or "").strip()
        if not club_uid:
            raise ProviderError("LundaPadel: не указан UUID клуба (external_id).")

        requested_dates = iter_dates(date_from, date_to)
        if not requested_dates:
            return []

        http = session or self.create_session()

        # 1. Получаем конфигурацию виджета клуба (вид спорта, min/max длительность, крытость).
        form_cfg = _post_lunda(
            http,
            "/booking2/form-config",
            {
                "system": "WIDGET",
                "forGame": False,
                "preferredClubs": [club_uid],
            },
            timeout=self.timeout,
        )

        sport_type = str(cfg.get("sport_type") or "").strip().upper()
        if not sport_type:
            raw_sports = form_cfg.get("sportTypes")
            if isinstance(raw_sports, dict) and raw_sports:
                sport_keys = [str(k).strip().upper() for k in raw_sports.keys()]
                # Если карточка площадки — падел, предпочитаем PADEL; иначе TENNIS/первый доступный.
                court_sport = str(
                    getattr(getattr(source, "court", None), "venue_sport", "") or ""
                ).lower()
                if court_sport == "padel" and "PADEL" in sport_keys:
                    sport_type = "PADEL"
                elif "TENNIS" in sport_keys:
                    sport_type = "TENNIS"
                else:
                    sport_type = sport_keys[0]
            else:
                sport_type = DEFAULT_SPORT_TYPE

        try:
            min_duration = int(
                cfg.get("min_booking_minutes")
                or form_cfg.get("minDuration")
                or DEFAULT_DURATION_MINUTES
            )
        except (TypeError, ValueError):
            min_duration = DEFAULT_DURATION_MINUTES
        min_duration = max(30, min_duration)

        configured_step = (
            max(15, int(cfg["step_minutes"])) if cfg.get("step_minutes") else None
        )
        configured_price = to_decimal_price(cfg.get("price_per_hour"))
        fetch_offers = bool(cfg.get("fetch_offers", True))
        max_offer_probes = max(
            0,
            int(cfg.get("max_offer_probes_per_day", DEFAULT_MAX_OFFER_PROBES_PER_DAY)),
        )
        include_kw = cfg.get("include_keywords")
        exclude_kw = cfg.get("exclude_keywords")

        closure_types = form_cfg.get("courtClosureTypes")
        default_is_indoor: bool | None = None
        if isinstance(closure_types, dict) and len(closure_types) == 1:
            default_is_indoor = _closure_to_is_indoor(next(iter(closure_types.keys())))

        default_label = str(cfg.get("court_label") or "").strip() or (
            "Падел-корт" if sport_type == "PADEL" else "Теннисный корт"
        )

        # 2. Запрашиваем доступные даты и длительности одним вызовом.
        avail_dates_res = _post_lunda(
            http,
            "/booking2/available-dates",
            {
                "system": "WIDGET",
                "preferredClubs": [club_uid],
                "datePeriodBegin": date_from.isoformat(),
                "datePeriodEnd": date_to.isoformat(),
                "courtsCount": 1,
                "sportType": sport_type,
            },
            timeout=self.timeout,
        )
        dates_with_durations: dict[date, list[int]] = {}
        for entry in avail_dates_res.get("dates") or []:
            if not isinstance(entry, dict):
                continue
            raw_date = str(entry.get("date") or "").strip()
            try:
                day = date.fromisoformat(raw_date[:10])
            except ValueError:
                continue
            if day < date_from or day > date_to:
                continue
            durs: list[int] = []
            for d_item in entry.get("durations") or []:
                if not isinstance(d_item, dict):
                    continue
                club_uids = d_item.get("clubUids") or []
                if club_uids and club_uid not in club_uids:
                    continue
                try:
                    d_val = int(d_item.get("duration") or 0)
                except (TypeError, ValueError):
                    continue
                if d_val >= min_duration:
                    durs.append(d_val)
            if durs:
                dates_with_durations[day] = sorted(set(durs))

        result: list[SlotData] = []

        # 3. Для каждого доступного дня загружаем свободные старты.
        for day in sorted(dates_with_durations.keys()):
            day_durs = dates_with_durations[day]
            query_duration = min_duration if min_duration in day_durs else day_durs[0]
            slots_res = _post_lunda(
                http,
                "/booking2/available-slots",
                {
                    "system": "WIDGET",
                    "clubUids": [club_uid],
                    "date": day.isoformat(),
                    "duration": query_duration,
                    "courtsCount": 1,
                    "sportType": sport_type,
                },
                timeout=self.timeout,
            )

            raw_iso_by_min: dict[int, str] = {}
            for club_block in slots_res.get("clubSlots") or []:
                if not isinstance(club_block, dict):
                    continue
                for group in club_block.get("slotGroups") or []:
                    if not isinstance(group, dict):
                        continue
                    for item in group.get("slots") or []:
                        if not isinstance(item, dict) or item.get("past"):
                            continue
                        raw_iso = str(item.get("slot") or "").strip()
                        parsed = _parse_slot_iso(raw_iso)
                        if parsed is None:
                            continue
                        slot_date, start_min = parsed
                        if slot_date != day:
                            continue
                        raw_iso_by_min.setdefault(start_min, raw_iso)

            starts = sorted(raw_iso_by_min.keys())
            if not starts:
                continue

            # 4. Точечно опрашиваем /booking2/offers для нескольких слотов дня,
            # чтобы получить реальные цены и названия категорий кортов.
            probed_price_by_min: dict[int, Decimal] = {}
            probed_label = default_label
            probed_indoor = default_is_indoor

            if fetch_offers and max_offer_probes > 0 and configured_price is None:
                probe_idxs = _select_probe_indices(len(starts), max_offer_probes)
                for idx in probe_idxs:
                    start_min = starts[idx]
                    try:
                        offers_res = _post_lunda(
                            http,
                            "/booking2/offers",
                            {
                                "system": "WIDGET",
                                "clubUid": club_uid,
                                "courtsCount": 1,
                                "slot": raw_iso_by_min[start_min],
                                "duration": query_duration,
                                "sportType": sport_type,
                            },
                            timeout=self.timeout,
                        )
                    except ProviderError:
                        continue

                    best_price: Decimal | None = None
                    for offer in offers_res.get("oneCourtOffers") or []:
                        if not isinstance(offer, dict):
                            continue
                        cats = offer.get("categories") or []
                        cat_name = ""
                        cat_indoor: bool | None = None
                        if (
                            isinstance(cats, list)
                            and cats
                            and isinstance(cats[0], dict)
                        ):
                            cat_name = str(cats[0].get("categoryName") or "").strip()
                            cat_indoor = _closure_to_is_indoor(
                                cats[0].get("courtClosureType")
                            )
                        if cat_name and not matches_label_filters(
                            cat_name,
                            include_keywords=include_kw,
                            exclude_keywords=exclude_kw,
                        ):
                            continue
                        raw_p = to_decimal_price(offer.get("price"))
                        if raw_p is not None:
                            hourly = (
                                (
                                    raw_p * Decimal(60) / Decimal(query_duration)
                                ).quantize(Decimal("0.01"))
                                if query_duration != 60
                                else raw_p
                            )
                            if best_price is None or hourly < best_price:
                                best_price = hourly
                        if probed_label == default_label and cat_name:
                            probed_label = cat_name
                        if probed_indoor is None and cat_indoor is not None:
                            probed_indoor = cat_indoor

                    if best_price is not None:
                        probed_price_by_min[start_min] = best_price

            step_min = configured_step or _infer_step_minutes(
                starts, default_step=DEFAULT_STEP_MINUTES
            )
            durations = compute_continuous_durations(starts, step_minutes=step_min)
            extra_tail = max(0, query_duration - step_min)

            # Если для дня удалось получить цены из пробных слотов,
            # подставляем ближайшую по времени пробу (цены в клубах меняются по прайм-тайм блокам).
            probed_sorted = sorted(probed_price_by_min.keys())

            for start_min in starts:
                max_dur = durations[start_min] + extra_tail
                if max_dur < min_duration:
                    continue

                slot_price = configured_price
                if slot_price is None and start_min in probed_price_by_min:
                    slot_price = probed_price_by_min[start_min]
                elif slot_price is None and probed_sorted:
                    nearest = min(probed_sorted, key=lambda p: abs(p - start_min))
                    slot_price = probed_price_by_min[nearest]

                result.append(
                    SlotData(
                        date=day,
                        start_minute=start_min,
                        duration_minutes=step_min,
                        max_duration_minutes=max_dur,
                        court_label=probed_label,
                        price=slot_price,
                        is_indoor=probed_indoor,
                    )
                )

        return result
