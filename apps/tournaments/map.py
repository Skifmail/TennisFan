"""Данные интерактивной карты турниров по городам."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from django.conf import settings
from django.urls import reverse
from loguru import logger

from apps.core.city_map_coordinates import (
    AmbiguousLocalityError,
    LocalityCoordinates,
    load_reference_localities,
    resolve_locality,
)
from apps.core.localities import ST_CITY
from apps.core.models import City
from apps.core.text_search import filter_field_contains_ci

from .landing import resolve_landing
from .models import Tournament
from .platform_home import (
    CLUB_FILTER_CLUB_ONLY,
    CLUB_FILTER_PLATFORM,
    order_tournaments_active_first,
)

_FALLBACK_COORDS: dict[str, tuple[float, float]] = {
    "Москва": (55.7558, 37.6173),
    "Санкт-Петербург": (59.9343, 30.3351),
    "Казань": (55.7961, 49.1064),
    "Екатеринбург": (56.8389, 60.6057),
    "Новосибирск": (55.0084, 82.9357),
}


@dataclass(frozen=True)
class _CityPlace:
    """Населённый пункт с координатами для точки на карте."""

    identity: tuple[str, str, str]
    label: str
    raw_city: str
    lat: float
    lng: float


def _stored_localities() -> list[LocalityCoordinates]:
    """Записи справочника населённых пунктов с координатами.

    Returns:
        list[LocalityCoordinates]: Города, пгт и сёла из базы.
    """
    return [
        LocalityCoordinates(
            row.name,
            row.region,
            row.settlement_type,
            (
                (float(row.lat), float(row.lng))
                if row.lat is not None and row.lng is not None
                else None
            ),
        )
        for row in City.objects.all()
    ]


def _reference_localities() -> tuple[LocalityCoordinates, ...]:
    """Проверенный CSV-справочник координат.

    Returns:
        tuple[LocalityCoordinates, ...]: Записи КЛАДР с координатами.
    """
    return load_reference_localities(
        Path(settings.BASE_DIR) / "static" / "documents" / "city.csv"
    )


def _city_place(
    raw_city: str,
    stored: list[LocalityCoordinates],
    reference: tuple[LocalityCoordinates, ...],
) -> _CityPlace | None:
    """Определить населённый пункт и координаты по названию города турнира.

    Args:
        raw_city: Значение поля города у турнира.
        stored: Записи справочника из базы.
        reference: Записи проверенного CSV-справочника.

    Returns:
        _CityPlace | None: Город с координатами или ``None``, если точку
        нельзя поставить однозначно.
    """
    cleaned = " ".join((raw_city or "").split())
    if not cleaned:
        return None
    try:
        locality = resolve_locality(cleaned, stored, reference)
    except AmbiguousLocalityError:
        logger.warning("Неоднозначный населённый пункт на карте турниров", city=cleaned)
        return None
    coords = locality.coordinates
    if coords is None and not locality.region and locality.settlement_type == ST_CITY:
        coords = _FALLBACK_COORDS.get(locality.name)
    if coords is None:
        return None
    return _CityPlace(
        identity=locality.identity,
        label=locality.label,
        raw_city=cleaned,
        lat=float(coords[0]),
        lng=float(coords[1]),
    )


def _city_url(city: str, filters: dict[str, str]) -> str:
    """Ссылка на каталог турниров, отфильтрованный по городу.

    Args:
        city: Исходное название населённого пункта.
        filters: Активные фильтры каталога.

    Returns:
        str: Адрес страницы турниров с фильтром по городу.
    """
    params = [(key, value) for key, value in filters.items() if value]
    params.append(("city", city))
    return f"{reverse('tournament_list')}?{urlencode(params)}"


def _tournament_item(tournament: Tournament) -> dict[str, Any]:
    """Описание одного турнира для балуна карты.

    Args:
        tournament: Турнир из каталога.

    Returns:
        dict[str, Any]: Данные турнира для фронтенда.
    """
    start_date = (
        tournament.start_date.strftime("%d.%m.%Y") if tournament.start_date else ""
    )
    return {
        "id": tournament.pk,
        "name": tournament.name,
        "url": reverse("tournament_detail", args=[tournament.slug]),
        "date": start_date,
        "status": tournament.get_status_display(),
        "sport": tournament.get_sport_display(),
        "variant": tournament.get_variant_display(),
        "club": tournament.club.name if tournament.club_id else "",
    }


def _city_group(
    grouped: OrderedDict[tuple[str, str, str], dict[str, Any]],
    place: _CityPlace,
    filters: dict[str, str],
) -> dict[str, Any]:
    """Получить или создать группу города для карты турниров.

    Args:
        grouped: Города, уже добавленные на карту.
        place: Населённый пункт с координатами.
        filters: Активные фильтры каталога.

    Returns:
        dict[str, Any]: Изменяемая группа города.
    """
    group = grouped.get(place.identity)
    if group is None:
        group = {
            "id": len(grouped) + 1,
            "name": place.label,
            "lat": place.lat,
            "lng": place.lng,
            "city_url": _city_url(place.raw_city, filters),
            "tournaments": [],
        }
        grouped[place.identity] = group
    return group


def build_tournaments_map(
    *,
    sport: str = "tennis",
    city: str = "",
    status: str = "",
    category: str = "",
    region: str = "",
    area: str = "",
    variant: str = "",
    club: str = "",
) -> list[dict[str, Any]]:
    """Собрать турниры по городам для интерактивной карты.

    Ограничений на число турниров в городе нет: в балун попадают все
    турниры, подходящие под активные фильтры.

    Args:
        sport: Код вида спорта или ``all``.
        city: Фильтр по населённому пункту.
        status: Фильтр по статусу турнира.
        category: Фильтр по категории участников.
        region: Слаг региона посадочной страницы.
        area: Слаг района или города области.
        variant: Фильтр по формату (``singles``/``doubles``).
        club: Фильтр по клубу.

    Returns:
        list[dict[str, Any]]: Города с координатами и турнирами.
    """
    landing = resolve_landing(region, area, variant)
    tournaments = Tournament.objects.all()
    if landing.region:
        tournaments = tournaments.filter(region=landing.region)
    if landing.area is not None:
        tournaments = tournaments.filter(geo_area=landing.area)
    if sport != "all":
        tournaments = tournaments.filter(sport=sport)
    if city:
        tournaments = filter_field_contains_ci(
            tournaments, "city", city, annotation="_tmap_city_l"
        )
    if status:
        tournaments = tournaments.filter(status=status)
    if category:
        tournaments = tournaments.filter(
            allowed_categories__category=category
        ).distinct()
    if landing.variant:
        tournaments = tournaments.filter(variant=landing.variant)
    if club == CLUB_FILTER_PLATFORM:
        tournaments = tournaments.filter(club__isnull=True)
    elif club == CLUB_FILTER_CLUB_ONLY:
        tournaments = tournaments.filter(club__isnull=False)
    elif club:
        tournaments = tournaments.filter(club__slug=club)
    tournaments = order_tournaments_active_first(tournaments).select_related("club")

    filters = {
        "sport": sport if sport != "tennis" else "",
        "status": status,
        "category": category,
        "region": region,
        "area": area,
        "variant": landing.variant,
        "club": club,
    }
    stored = _stored_localities()
    reference = _reference_localities()
    grouped: OrderedDict[tuple[str, str, str], dict[str, Any]] = OrderedDict()

    for tournament in tournaments:
        place = _city_place(tournament.city, stored, reference)
        if place is None:
            continue
        group = _city_group(grouped, place, filters)
        group["tournaments"].append(_tournament_item(tournament))

    result: list[dict[str, Any]] = []
    for group in grouped.values():
        items = group["tournaments"]
        group["tournaments_total"] = len(items)
        group["tournaments"] = items
        result.append(group)
    result.sort(key=lambda city: (-city["tournaments_total"], city["name"]))
    return result
