"""Реестр провайдеров онлайн-расписания кортов."""

from __future__ import annotations

from ..types import ProviderError
from .base import BaseScheduleProvider
from .findsport import FindSportProvider
from .go2sport import Go2SportProvider
from .lundapadel import LundaPadelProvider
from .reservi import ReserviProvider
from .s3booking import S3BookingProvider
from .vivacrm import VivaCrmProvider
from .yclients import YclientsProvider

_PROVIDERS: dict[str, BaseScheduleProvider] = {
    FindSportProvider.provider_code: FindSportProvider(),
    Go2SportProvider.provider_code: Go2SportProvider(),
    LundaPadelProvider.provider_code: LundaPadelProvider(),
    ReserviProvider.provider_code: ReserviProvider(),
    S3BookingProvider.provider_code: S3BookingProvider(),
    VivaCrmProvider.provider_code: VivaCrmProvider(),
    YclientsProvider.provider_code: YclientsProvider(),
}


def get_provider(provider_code: str) -> BaseScheduleProvider:
    """Вернуть экземпляр провайдера по его коду.

    Args:
        provider_code: Код провайдера (findsport, go2sport, lundapadel, reservi, s3booking, vivacrm, yclients).

    Returns:
        BaseScheduleProvider: Адаптер провайдера.

    Raises:
        ProviderError: Если провайдер не зарегистрирован.
    """
    provider = _PROVIDERS.get(provider_code)
    if provider is None:
        raise ProviderError(f"Неизвестный провайдер расписания: {provider_code!r}")
    return provider


__all__ = [
    "BaseScheduleProvider",
    "FindSportProvider",
    "Go2SportProvider",
    "LundaPadelProvider",
    "ReserviProvider",
    "S3BookingProvider",
    "VivaCrmProvider",
    "YclientsProvider",
    "get_provider",
]
