"""Данные интерактивной карты спаррингов и игроков по городам."""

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
from apps.core.image_variants import avatar_urls
from apps.core.localities import ST_CITY
from apps.core.models import City
from apps.users.models import Player

from .models import (
    DoublesMatchRequest,
    DoublesMatchRequestStatus,
    SparringInvitation,
    SparringRequest,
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
    """Определить населённый пункт и координаты по строке профиля.

    Args:
        raw_city: Значение поля города у игрока или заявки.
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
        logger.warning(
            "Неоднозначный населённый пункт на карте спаррингов", city=cleaned
        )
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


def _city_url(city: str, sport: str) -> str:
    """Ссылка на ленту заявок, отфильтрованную по городу.

    Args:
        city: Исходное название населённого пункта.
        sport: Вид спорта текущей ленты.

    Returns:
        str: Адрес страницы спаррингов с фильтром по городу.
    """
    return f"{reverse('sparring_list')}?{urlencode({'sport': sport, 'city': city})}"


def _request_item(
    *,
    pk: int,
    kind: str,
    label: str,
    author: Player,
    is_friendly: bool,
    url: str,
) -> dict[str, Any]:
    """Описание одной активной заявки для балуна карты.

    Args:
        pk: Идентификатор заявки.
        kind: Код формата (``singles``, ``classic``, ``team``).
        label: Подпись формата.
        author: Автор заявки.
        is_friendly: Признак дружеского матча.
        url: Ссылка на заявку или ленту с фильтром.

    Returns:
        dict[str, Any]: Данные заявки для фронтенда.
    """
    return {
        "id": pk,
        "kind": kind,
        "label": label,
        "author": str(author),
        "level": author.get_skill_level_display(),
        "is_friendly": bool(is_friendly),
        "url": url,
    }


def _requests_city_group(
    grouped: OrderedDict[tuple[str, str, str], dict[str, Any]],
    place: _CityPlace,
    sport: str,
) -> dict[str, Any]:
    """Получить или создать группу города для карты заявок.

    Args:
        grouped: Города, уже добавленные на карту.
        place: Населенный пункт с координатами.
        sport: Вид спорта текущей ленты.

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
            "city_url": _city_url(place.raw_city, sport),
            "requests": [],
        }
        grouped[place.identity] = group
    return group


def build_sparring_requests_map(
    *,
    sport: str = "tennis",
    formats: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Собрать активные спарринги по городам для карты.

    Args:
        sport: Код вида спорта или ``all``.
        formats: Выбранные форматы; пустой набор означает все.

    Returns:
        list[dict[str, Any]]: Города с координатами и активными заявками.
    """
    stored = _stored_localities()
    reference = _reference_localities()

    singles = (
        SparringRequest.objects.filter(
            status=SparringRequest.Status.ACTIVE,
            match_type="singles",
        )
        .select_related("player__user")
        .order_by("-created_at")
    )
    doubles = (
        DoublesMatchRequest.objects.filter(
            status__in=(
                DoublesMatchRequestStatus.OPEN,
                DoublesMatchRequestStatus.FORMING,
                DoublesMatchRequestStatus.READY,
            )
        )
        .select_related("created_by__user")
        .order_by("-created_at")
    )
    if sport != "all":
        singles = singles.filter(sport=sport)
        doubles = doubles.filter(sport=sport)
    if formats:
        if "singles" not in formats:
            singles = singles.none()
        kinds = [
            "classic" if code == "doubles" else "team"
            for code in formats
            if code != "singles"
        ]
        doubles = doubles.filter(kind__in=kinds) if kinds else doubles.none()

    grouped: OrderedDict[tuple[str, str, str], dict[str, Any]] = OrderedDict()

    for request in singles:
        place = _city_place(request.city, stored, reference)
        if place is None:
            continue
        group = _requests_city_group(grouped, place, sport)
        group["requests"].append(
            _request_item(
                pk=request.pk,
                kind="singles",
                label="Одиночный 1×1",
                author=request.player,
                is_friendly=request.is_friendly,
                url=_city_url(request.city, sport),
            )
        )

    for request in doubles:
        place = _city_place(request.city, stored, reference)
        if place is None:
            continue
        group = _requests_city_group(grouped, place, sport)
        group["requests"].append(
            _request_item(
                pk=request.pk,
                kind=request.kind,
                label=request.get_kind_display(),
                author=request.created_by,
                is_friendly=request.is_friendly,
                url=reverse("doubles_detail", args=[request.pk]),
            )
        )

    result: list[dict[str, Any]] = []
    for group in grouped.values():
        requests = group["requests"]
        group["requests_total"] = len(requests)
        group["requests"] = requests
        result.append(group)
    result.sort(key=lambda city: (-city["requests_total"], city["name"]))
    return result


def _players_city_group(
    grouped: OrderedDict[tuple[str, str, str], dict[str, Any]],
    place: _CityPlace,
    viewer_identity: tuple[str, str, str] | None,
) -> dict[str, Any]:
    """Получить или создать группу города для карты игроков.

    Args:
        grouped: Города, уже добавленные на карту.
        place: Населенный пункт с координатами.
        viewer_identity: Идентичность города зрителя.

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
            "is_local": viewer_identity == place.identity,
            "players": [],
        }
        grouped[place.identity] = group
    return group


def _player_item(player: Player, *, pending: bool) -> dict[str, Any]:
    """Описание игрока для балуна карты приглашений.

    Args:
        player: Игрок платформы.
        pending: Есть ли уже активное приглашение от зрителя.

    Returns:
        dict[str, Any]: Данные игрока для фронтенда.
    """
    avatar_thumb, avatar_full = avatar_urls(player.avatar)
    return {
        "id": player.pk,
        "name": str(player),
        "city": player.city,
        "avatar_url": avatar_full,
        "avatar_thumb_url": avatar_thumb,
        "level": player.get_skill_level_display(),
        "ntrp": float(player.ntrp_level or 0),
        "points": int(round(float(player.total_points or 0))),
        "pending": pending,
        "invite_url": reverse("sparring_invite")
        + "?"
        + urlencode({"invitee": player.pk}),
    }


def build_sparring_players_map(viewer: Player) -> list[dict[str, Any]]:
    """Собрать игроков платформы по городам для карты приглашений.

    Args:
        viewer: Игрок, открывший страницу; исключается из карты.

    Returns:
        list[dict[str, Any]]: Города с координатами и игроками.
    """
    stored = _stored_localities()
    reference = _reference_localities()
    viewer_place = _city_place(viewer.city, stored, reference)
    viewer_identity = viewer_place.identity if viewer_place is not None else None

    pending_ids = set(
        SparringInvitation.objects.filter(
            inviter=viewer,
            status=SparringInvitation.Status.PENDING,
        ).values_list("invitee_id", flat=True)
    )
    players = (
        Player.objects.filter(is_bye=False, is_verified=True, user__is_active=True)
        .exclude(pk=viewer.pk)
        .select_related("user")
        .order_by("-total_points", "user__last_name", "user__first_name")
    )

    grouped: OrderedDict[tuple[str, str, str], dict[str, Any]] = OrderedDict()
    for player in players:
        place = _city_place(player.city, stored, reference)
        if place is None:
            continue
        group = _players_city_group(grouped, place, viewer_identity)
        group["players"].append(_player_item(player, pending=player.pk in pending_ids))

    result: list[dict[str, Any]] = []
    for group in grouped.values():
        city_players = group["players"]
        group["players_total"] = len(city_players)
        group["players"] = city_players
        result.append(group)
    result.sort(
        key=lambda city: (
            not city["is_local"],
            -city["players_total"],
            city["name"],
        )
    )
    return result
