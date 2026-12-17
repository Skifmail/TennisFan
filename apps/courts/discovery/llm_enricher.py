"""Извлечение структурированных характеристик и описания корта через GigaChat."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from loguru import logger

from apps.core.gigachat import GigaChatClient, GigaChatError
from apps.core.sports import VenueSport
from apps.courts.surfaces import (
    normalize_padel_surface_codes,
    normalize_surface_codes,
)

_SYSTEM_PROMPT = """Ты помощник редактора каталога теннисных и падел-кортов TennisFan.
Тебе даны официальные данные организации из картографического справочника (2ГИС / Яндекс Карты) и текст с сайта клуба.
Твоя задача — аккуратно заполнить карточку корта строго в формате JSON (без пояснений вокруг).

ПРАВИЛА:
1. Ничего не выдумывай. Если на сайте нет информации о цене, количестве кортов или услуге — ставь null (для чисел/строк) или false (для булевых флагов) и добавь короткую заметку в review_notes.
2. Поле description: напиши живое, грамотное, полезное описание клуба для игроков (2–4 предложения на русском, без рекламных штампов вроде «уникальный» и без контактов/телефонов в тексте).
3. venue_sport: строго одно из "tennis", "padel", "both".
4. Покрытия теннисных кортов (indoor_surfaces и outdoor_surfaces): массивы строго из кодов "hard", "clay", "teraflex", "other".
5. Покрытия падел-кортов (padel_surfaces): массив строго из кодов "artificial_grass", "mondo", "other".
6. Цены (rental_price_min, rental_price_max): целые числа в рублях за час аренды корта (не тренировки!), либо null если цен нет.
7. Верни ровно один JSON-объект со следующими ключами:
{
  "description": "строка",
  "venue_sport": "tennis" | "padel" | "both",
  "courts_count": 1,
  "is_indoor": true | false,
  "is_outdoor": true | false,
  "indoor_surfaces": ["hard"],
  "outdoor_surfaces": [],
  "has_glass_walls": false,
  "padel_surfaces": [],
  "has_lighting": true,
  "racket_rental": false,
  "has_parking": false,
  "racket_stringing": false,
  "has_training": false,
  "sells_balls": false,
  "sells_water": false,
  "multiple_payment_methods": false,
  "working_hours": "строка или пусто",
  "district": "район города/метро, если понятно из текста, иначе пусто",
  "rental_price_min": null,
  "rental_price_max": null,
  "review_notes": ["что стоит проверить вручную"]
}"""


@dataclass(slots=True)
class EnrichedCourtData:
    """Структурированные поля, извлечённые GigaChat из сайта клуба."""

    description: str = ""
    venue_sport: str = str(VenueSport.TENNIS)
    courts_count: int = 1
    is_indoor: bool = False
    is_outdoor: bool = False
    indoor_surfaces: list[str] = field(default_factory=list)
    outdoor_surfaces: list[str] = field(default_factory=list)
    has_glass_walls: bool = False
    padel_surfaces: list[str] = field(default_factory=list)
    has_lighting: bool = True
    racket_rental: bool = False
    has_parking: bool = False
    racket_stringing: bool = False
    has_training: bool = False
    sells_balls: bool = False
    sells_water: bool = False
    multiple_payment_methods: bool = False
    working_hours: str = ""
    district: str = ""
    rental_price_min: Decimal | None = None
    rental_price_max: Decimal | None = None
    review_notes: list[str] = field(default_factory=list)
    llm_used: bool = False


def _to_decimal_price(val: Any) -> Decimal | None:
    """Преобразовать цену в Decimal (в разумных пределах 200..50000 ₽/час)."""
    if val is None or isinstance(val, bool):
        return None
    try:
        num = Decimal(str(val).replace(" ", "").replace(",", "."))
    except (InvalidOperation, ValueError):
        return None
    if num < 200 or num > 50000:
        return None
    return num.quantize(Decimal("0.01"))


def _to_int_courts(val: Any) -> int:
    """Преобразовать количество кортов в int (1..60)."""
    if val is None or isinstance(val, bool):
        return 1
    try:
        n = int(val)
    except (TypeError, ValueError):
        return 1
    return max(1, min(n, 60))


def _to_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "да"):
            return True
        if low in ("false", "0", "no", "нет"):
            return False
    return default


def enrich_court_with_gigachat(
    *,
    name: str,
    city: str,
    address: str,
    categories: list[str],
    working_hours: str,
    website_title: str,
    website_meta: str,
    website_text: str,
    default_sport: str = "tennis",
    client: GigaChatClient | None = None,
) -> EnrichedCourtData:
    """Заполнить описание и характеристики клуба через GigaChat.

    Если GigaChat не настроен или вернул ошибку — возвращает пустой EnrichedCourtData
    с ``llm_used=False``, не прерывая общий конвейер.
    """
    llm = client or GigaChatClient()
    if not llm.is_configured:
        return EnrichedCourtData(venue_sport=default_sport, llm_used=False)

    context = {
        "name": name,
        "city": city,
        "address": address,
        "categories": categories,
        "working_hours_from_maps": working_hours,
        "website_title": website_title,
        "website_meta_description": website_meta,
        "website_text_excerpt": (website_text or "")[:6500],
    }
    user_prompt = (
        "Данные о теннисном/падел-клубе (JSON):\n"
        + json.dumps(context, ensure_ascii=False)
        + "\n\nВерни только итоговый JSON-объект по схеме."
    )

    try:
        raw = llm.chat_json(
            system_prompt=_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.15,
            max_tokens=1400,
        )
    except GigaChatError as exc:
        logger.warning("GigaChat обогащение не удалось для «{}»: {}", name, exc)
        return EnrichedCourtData(
            venue_sport=default_sport,
            llm_used=False,
            review_notes=[f"GigaChat ошибка: {exc}"],
        )

    sport = str(raw.get("venue_sport") or default_sport).strip().lower()
    if sport not in VenueSport.values:
        sport = default_sport

    p_min = _to_decimal_price(raw.get("rental_price_min"))
    p_max = _to_decimal_price(raw.get("rental_price_max"))
    if p_min is not None and p_max is not None and p_min > p_max:
        p_min, p_max = p_max, p_min

    raw_notes = raw.get("review_notes")
    notes: list[str] = []
    if isinstance(raw_notes, list):
        notes = [str(n).strip() for n in raw_notes if str(n).strip()][:10]

    return EnrichedCourtData(
        description=str(raw.get("description") or "").strip()[:3000],
        venue_sport=sport,
        courts_count=_to_int_courts(raw.get("courts_count")),
        is_indoor=_to_bool(raw.get("is_indoor"), False),
        is_outdoor=_to_bool(raw.get("is_outdoor"), False),
        indoor_surfaces=normalize_surface_codes(raw.get("indoor_surfaces") or []),
        outdoor_surfaces=normalize_surface_codes(raw.get("outdoor_surfaces") or []),
        has_glass_walls=_to_bool(raw.get("has_glass_walls"), False),
        padel_surfaces=normalize_padel_surface_codes(raw.get("padel_surfaces") or []),
        has_lighting=_to_bool(raw.get("has_lighting"), True),
        racket_rental=_to_bool(raw.get("racket_rental"), False),
        has_parking=_to_bool(raw.get("has_parking"), False),
        racket_stringing=_to_bool(raw.get("racket_stringing"), False),
        has_training=_to_bool(raw.get("has_training"), False),
        sells_balls=_to_bool(raw.get("sells_balls"), False),
        sells_water=_to_bool(raw.get("sells_water"), False),
        multiple_payment_methods=_to_bool(raw.get("multiple_payment_methods"), False),
        working_hours=str(raw.get("working_hours") or "").strip()[:255],
        district=str(raw.get("district") or "").strip()[:100],
        rental_price_min=p_min,
        rental_price_max=p_max,
        review_notes=notes,
        llm_used=True,
    )
