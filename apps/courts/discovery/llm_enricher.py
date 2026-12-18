"""Извлечение структурированных характеристик и описания корта через GigaChat."""

from __future__ import annotations

import json
import re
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

from .base import detect_sport_evidence, is_placeholder_address

_SYSTEM_PROMPT = """Ты помощник редактора каталога теннисных и падел-кортов TennisFan.
Тебе даны данные организации из картографического справочника (2ГИС / Яндекс Карты) и текст с официального сайта клуба.
Твоя задача — аккуратно заполнить карточку корта строго в формате JSON (без пояснений вокруг).

ПРАВИЛА:
1. Ничего не выдумывай. Используй только факты из переданных данных. Если в данных нет информации о цене, количестве кортов, покрытии, парковке, прокате или услуге — ставь null (для чисел/строк) или false (для булевых флагов) и при необходимости добавь короткую заметку в review_notes.
2. Поле description: напиши живое, грамотное, полезное описание клуба для игроков (2–4 предложения на русском) строго по переданным фактам. Не добавляй рекламных штампов вроде «уникальный», не упоминай сайт, отсутствие данных или контакты/телефоны в тексте. Не приписывай клубу удобства, покрытия, корты, услуги и цены, которых нет в данных. Если фактов мало, напиши 1–2 нейтральных фактических предложения по данным справочника (название, город, адрес, категории, часы), без недоказанных характеристик.
   В тексте сайта могут встречаться отзывы, оценки, рейтинги и другой пользовательский контент (например, на сайтах-визитках Яндекс Карт) — полностью игнорируй их. Не пересказывай и не цитируй отзывы, не делай из них выводов о клубе, не пиши «в отзывах отмечают», «пользователи хвалят», «по отзывам», не упоминай рейтинг и число оценок.
3. venue_sport: строго одно из "tennis", "padel", "both" и только на основе переданных данных. Не противоречь названию, категориям и тексту: если данных только о теннисе — "tennis", только о паделе — "padel", явно есть и теннис, и падел — "both".
4. Покрытия теннисных кортов (indoor_surfaces и outdoor_surfaces): массивы строго из кодов "hard", "clay", "teraflex", "other".
5. Покрытия падел-кортов (padel_surfaces): массив строго из кодов "artificial_grass", "mondo", "other".
6. Цены (rental_price_min, rental_price_max): целые числа в рублях за час аренды корта (не тренировки!), либо null если цен нет.
7. В review_notes перечисляй только то, что действительно не удалось подтвердить по переданным данным. Не пиши «на сайте нет…» или «цена не найдена на сайте», если это не следует из переданного текста сайта.
8. Верни ровно один JSON-объект со следующими ключами:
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


def _description_mentions_reviews(description: str) -> bool:
    """Проверить, что описание опирается на отзывы, рейтинги или UGC.

    Args:
        description: Описание, сгенерированное моделью.

    Returns:
        bool: True, если текст пересказывает отзывы вместо официальных фактов.
    """
    text = (description or "").lower()
    if not text:
        return False
    review_patterns = (
        r"отзыв",
        r"рейтинг",
        r"\breviews?\b",
        r"\bratings?\b",
        r"(?:пользовател|посетител|гост|игрок|клиент)[а-яё]*\s+"
        r"(?:отмечают|хвалят|советуют|пишут|говорят|оценивают)",
    )
    return any(re.search(pattern, text) for pattern in review_patterns)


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


def build_directory_description(
    *,
    name: str,
    city: str,
    address: str = "",
    district: str = "",
    categories: list[str] | None = None,
    working_hours: str = "",
    venue_sport: str = "tennis",
) -> str:
    """Собрать фактическое описание клуба только из данных справочника.

    Используется, когда текст сайта недоступен или GigaChat не смог обработать
    карточку: описание не выдумывает удобства, цены и покрытия и не упоминает сайт.

    Args:
        name: Название организации.
        city: Город.
        address: Адрес.
        district: Район города.
        categories: Категории/рубрики справочника.
        working_hours: Часы работы.
        venue_sport: Вид спорта: ``tennis``, ``padel`` или ``both``.

    Returns:
        str: Фактическое описание для карточки кандидата.
    """
    clean_name = (name or "").strip() or "Клуб"
    clean_city = (city or "").strip()
    if venue_sport == "padel":
        sport_label = "падел"
    elif venue_sport == "both":
        sport_label = "теннис и падел"
    else:
        sport_label = "теннис"
    city_part = f" в городе {clean_city}" if clean_city else ""
    parts = [f"{clean_name} — площадка для игры в {sport_label}{city_part}."]

    location = "" if is_placeholder_address(address) else (address or "").strip()
    district_clean = (district or "").strip()
    if location:
        if district_clean and district_clean.lower() not in location.lower():
            location = f"{location}, {district_clean}"
        parts.append(f"Адрес: {location}.")
    elif district_clean:
        parts.append(f"Район: {district_clean}.")

    hours = (working_hours or "").strip()
    if hours:
        parts.append(f"Часы работы: {hours}.")

    sport_categories: list[str] = []
    for category in categories or []:
        clean_category = str(category or "").strip()
        low = clean_category.lower()
        if not clean_category:
            continue
        if any(
            keyword in low for keyword in ("теннис", "падел", "padel", "tennis", "корт")
        ):
            sport_categories.append(clean_category)
    if sport_categories:
        parts.append(
            "В карточке справочника указано: " + ", ".join(sport_categories[:3]) + "."
        )
    parts.append("Условия аренды кортов и услуги уточняйте у администрации клуба.")
    return " ".join(parts)[:3000]


def _resolve_venue_sport(
    *,
    default_sport: str,
    llm_sport: str,
    name: str,
    categories: list[str],
) -> str:
    """Согласовать вид спорта от модели с названием и категориями организации."""
    base = default_sport if default_sport in VenueSport.values else "tennis"
    evidence = detect_sport_evidence(name, categories)
    if evidence == {"tennis"}:
        return "tennis"
    if evidence == {"padel"}:
        return "padel"
    if evidence == {"tennis", "padel"}:
        if llm_sport in VenueSport.values:
            return llm_sport
        return "both" if base == "both" else base
    if llm_sport in VenueSport.values:
        return llm_sport
    return base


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
    district: str = "",
    client: GigaChatClient | None = None,
) -> EnrichedCourtData:
    """Заполнить описание и характеристики клуба через GigaChat.

    Если текст с сайта отсутствует, модель не вызывается: возвращается фактическое
    описание из данных справочника без выдуманных характеристик. Если GigaChat не
    настроен или вернул ошибку — возвращается такое же безопасное описание.

    Args:
        name: Название организации.
        city: Город.
        address: Адрес.
        categories: Категории/рубрики справочника.
        working_hours: Часы работы из справочника.
        website_title: Заголовок страницы сайта.
        website_meta: Meta description сайта.
        website_text: Видимый текст сайта.
        default_sport: Вид спорта запуска автопоиска.
        district: Район города из справочника.
        client: Опциональный клиент GigaChat (для тестов).

    Returns:
        EnrichedCourtData: Заполненные поля и признаки использования модели.
    """
    fallback_description = build_directory_description(
        name=name,
        city=city,
        address=address,
        district=district,
        categories=categories,
        working_hours=working_hours,
        venue_sport=default_sport,
    )
    llm = client or GigaChatClient()
    if not llm.is_configured:
        return EnrichedCourtData(
            description=fallback_description,
            venue_sport=default_sport,
            llm_used=False,
        )

    has_website_text = bool((website_text or "").strip())
    if not has_website_text:
        return EnrichedCourtData(
            description=fallback_description,
            venue_sport=default_sport,
            llm_used=False,
            review_notes=[
                "Текст сайта не получен — описание собрано из данных справочника, проверьте вручную."
            ],
        )

    context = {
        "name": name,
        "city": city,
        "address": address,
        "district": district,
        "categories": categories,
        "working_hours_from_maps": working_hours,
        "website_title": website_title,
        "website_meta_description": website_meta,
        "website_text_excerpt": website_text[:6500],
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
            description=fallback_description,
            venue_sport=default_sport,
            llm_used=False,
            review_notes=[f"GigaChat ошибка: {exc}"],
        )

    llm_sport = str(raw.get("venue_sport") or default_sport).strip().lower()
    sport = _resolve_venue_sport(
        default_sport=default_sport,
        llm_sport=llm_sport,
        name=name,
        categories=categories,
    )

    p_min = _to_decimal_price(raw.get("rental_price_min"))
    p_max = _to_decimal_price(raw.get("rental_price_max"))
    if p_min is not None and p_max is not None and p_min > p_max:
        p_min, p_max = p_max, p_min

    raw_notes = raw.get("review_notes")
    notes: list[str] = []
    if isinstance(raw_notes, list):
        notes = [str(n).strip() for n in raw_notes if str(n).strip()][:10]

    indoor_surfaces = normalize_surface_codes(raw.get("indoor_surfaces") or [])
    outdoor_surfaces = normalize_surface_codes(raw.get("outdoor_surfaces") or [])
    padel_surfaces = normalize_padel_surface_codes(raw.get("padel_surfaces") or [])
    if sport == "tennis":
        padel_surfaces = []
    elif sport == "padel":
        indoor_surfaces = []
        outdoor_surfaces = []

    is_indoor = _to_bool(raw.get("is_indoor"), False)
    is_outdoor = _to_bool(raw.get("is_outdoor"), False)
    if indoor_surfaces:
        is_indoor = True
    if outdoor_surfaces:
        is_outdoor = True

    description = str(raw.get("description") or "").strip()[:3000]
    mentions_reviews = _description_mentions_reviews(description)
    if len(description) < 30 or mentions_reviews:
        if mentions_reviews:
            notes.append(
                "Описание из GigaChat пересказывало отзывы — заменено "
                "фактическим описанием из справочника."
            )
            notes = notes[:10]
        description = fallback_description

    return EnrichedCourtData(
        description=description,
        venue_sport=sport,
        courts_count=_to_int_courts(raw.get("courts_count")),
        is_indoor=is_indoor,
        is_outdoor=is_outdoor,
        indoor_surfaces=indoor_surfaces,
        outdoor_surfaces=outdoor_surfaces,
        has_glass_walls=_to_bool(raw.get("has_glass_walls"), False),
        padel_surfaces=padel_surfaces,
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
