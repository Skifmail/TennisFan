"""Типы данных подсистемы онлайн-расписания кортов."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any


class ProviderError(RuntimeError):
    """Ошибка получения расписания у внешнего провайдера бронирования."""


@dataclass(frozen=True, slots=True)
class SlotData:
    """Нормализованный свободный слот корта, полученный от провайдера.

    Attributes:
        date: Календарная дата слота (в локальной зоне площадки).
        start_minute: Начало слота в минутах от 00:00 (например, 1140 для 19:00).
        duration_minutes: Базовый шаг слота в минутах (обычно 30 или 60).
        max_duration_minutes: Максимальная непрерывная длительность аренды от этого старта.
        court_label: Название конкретного корта или площадки (например, «Корт 3»).
        price: Цена аренды за час в рублях, если доступна у провайдера.
        is_indoor: Признак крытого корта (None — унаследовать от источника/клуба).
        surface: Покрытие корта (пустая строка — унаследовать от источника/клуба).
    """

    date: date
    start_minute: int
    duration_minutes: int = 60
    max_duration_minutes: int = 60
    court_label: str = ""
    price: Decimal | None = None
    is_indoor: bool | None = None
    surface: str = ""


@dataclass(frozen=True, slots=True)
class DetectedScheduleSource:
    """Найденный на сайте клуба виджет или система бронирования.

    Attributes:
        provider: Код провайдера (findsport, vivacrm, yclients, reservi, lundapadel, go2sport, s3booking, mobifitness).
        external_id: Извлечённый идентификатор клуба/виджета/площадки.
        booking_url: Прямая ссылка на страницу или виджет бронирования.
        config: Дополнительные параметры провайдера.
        supported: Поддерживается ли автоматическая синхронизация слотов.
        note: Пояснение для администратора.
    """

    provider: str
    external_id: str
    booking_url: str = ""
    config: dict[str, Any] = field(default_factory=dict)
    supported: bool = True
    note: str = ""
