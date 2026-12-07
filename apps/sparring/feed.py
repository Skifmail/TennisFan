"""Общая лента спаррингов с приоритетом города игрока и расстояния."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

from apps.core.home_city_counters import new_items_cutoff
from apps.core.locality_proximity import LocalityProximityIndex
from apps.juniors.models import JuniorSparringRequest, JuniorSparringResponse
from apps.sparring.models import (
    DoublesMatchRequest,
    SparringContact,
    SparringRequest,
    SparringResponse,
)

FEED_PAGE_SIZE: Final = 10
SparringFormat = Literal["singles", "doubles", "team", "junior"]


@dataclass(frozen=True)
class SparringFeedEntry:
    """Карточка общей ленты без изменения исходной заявки.

    Attributes:
        request: Одиночная, парная, командная или детская заявка.
        sparring_type: Формат для выбора шаблона карточки.
        is_local: Совпадает ли населённый пункт с городом зрителя.
        distance_km: Расстояние до города зрителя либо отсутствие координат.
        viewer_response: Собственный отклик зрителя на одиночную заявку, если есть.
        junior_viewer_response: Отклик зрителя на детскую заявку, если есть.
        is_new: Добавлена ли заявка не ранее 7 дней назад.
    """

    request: SparringRequest | DoublesMatchRequest | JuniorSparringRequest
    sparring_type: SparringFormat
    is_local: bool
    distance_km: float | None
    viewer_response: SparringResponse | None = None
    junior_viewer_response: JuniorSparringResponse | None = None
    is_new: bool = False

    @property
    def can_view_author_contacts(self) -> bool:
        """Разрешить контакты автора только после создания матча."""
        return (
            isinstance(self.request, SparringRequest)
            and self.viewer_response is not None
            and self.viewer_response.status == SparringResponse.ResponseStatus.ACCEPTED
        )

    @property
    def has_pending_response(self) -> bool:
        """Есть ли у зрителя ожидающий решения отклик на эту заявку."""
        return bool(
            (
                self.viewer_response is not None
                and self.viewer_response.status
                == SparringResponse.ResponseStatus.PENDING
            )
            or (
                self.junior_viewer_response is not None
                and self.junior_viewer_response.status
                == JuniorSparringResponse.Status.PENDING
            )
        )

    @property
    def author_contacts(self) -> list[SparringContact]:
        """Вернуть контакты автора только для разрешённой карточки."""
        if self.can_view_author_contacts and isinstance(self.request, SparringRequest):
            return self.request.contact_links()
        return []


def rank_sparring_feed(
    *,
    singles: Iterable[SparringRequest],
    doubles: Iterable[DoublesMatchRequest],
    viewer_city: str,
    viewer_id: int | None = None,
    juniors: Iterable[JuniorSparringRequest] = (),
    viewer_user_id: int | None = None,
    new_cutoff: datetime | None = None,
) -> list[SparringFeedEntry]:
    """Объединяет форматы: свой город, близкие города, дальние, неизвестные.

    При равном расстоянии первыми идут новые заявки; тип и PK обеспечивают
    стабильную пагинацию. Координаты разрешаются один раз для каждого названия,
    без сетевого геокодирования и запросов к базе на каждую карточку.

    Args:
        singles: Отфильтрованные одиночные заявки.
        doubles: Отфильтрованные парные и командные заявки.
        viewer_city: Населённый пункт из профиля; пустой для гостя.
        viewer_id: Профиль игрока зрителя для проверки его отклика.
            Отклики одиночных заявок должны быть предварительно загружены.
        juniors: Отфильтрованные заявки детей.
        viewer_user_id: Аккаунт зрителя для проверки отклика на детскую заявку.
        new_cutoff: Граница новизны по ``created_at``; по умолчанию 7 дней назад.

    Returns:
        Общая упорядоченная лента для последующей пагинации.
    """
    cutoff = new_cutoff if new_cutoff is not None else new_items_cutoff()
    index = LocalityProximityIndex(viewer_city)
    entries: list[SparringFeedEntry] = []

    def append(
        item: SparringRequest | DoublesMatchRequest | JuniorSparringRequest,
        kind: SparringFormat,
    ) -> None:
        proximity = index.get(item.city)
        viewer_response = None
        junior_viewer_response = None
        if (
            isinstance(item, SparringRequest)
            and viewer_id is not None
            and item.player_id != viewer_id
        ):
            viewer_response = next(
                (
                    response
                    for response in item.responses.all()
                    if response.respondent_id == viewer_id
                ),
                None,
            )
        if (
            isinstance(item, JuniorSparringRequest)
            and viewer_user_id is not None
            and item.guardian.user_id != viewer_user_id
        ):
            junior_viewer_response = next(
                (
                    response
                    for response in item.responses.all()
                    if (
                        (
                            response.player_id is not None
                            and response.player.user_id == viewer_user_id
                        )
                        or (
                            response.guardian_id is not None
                            and response.guardian.user_id == viewer_user_id
                        )
                    )
                ),
                None,
            )
        entries.append(
            SparringFeedEntry(
                item,
                kind,
                proximity.is_local,
                proximity.distance_km,
                viewer_response,
                junior_viewer_response,
                is_new=bool(item.created_at and item.created_at >= cutoff),
            )
        )

    for single in singles:
        append(single, "singles")
    for pair in doubles:
        append(pair, "team" if pair.kind == "team" else "doubles")
    for junior in juniors:
        append(junior, "junior")
    entries.sort(
        key=lambda row: (
            not row.is_local,
            row.distance_km if row.distance_km is not None else float("inf"),
            -row.request.created_at.timestamp(),
            row.sparring_type,
            row.request.pk,
        )
    )
    return entries
