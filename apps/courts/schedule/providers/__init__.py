"""Реестр провайдеров онлайн-расписания кортов."""

from __future__ import annotations

from ..types import ProviderError
from .base import BaseScheduleProvider
from .findsport import FindSportProvider
from .lundapadel import LundaPadelProvider
from .reservi import ReserviProvider
from .vivacrm import VivaCrmProvider
from .yclients import YclientsProvider

_PROVIDERS: dict[str, BaseScheduleProvider] = {
    FindSportProvider.provider_code: FindSportProvider(),
    LundaPadelProvider.provider_code: LundaPadelProvider(),
    ReserviProvider.provider_code: ReserviProvider(),
    VivaCrmProvider.provider_code: VivaCrmProvider(),
    YclientsProvider.provider_code: YclientsProvider(),
}


def get_provider(provider_code: str) -> BaseScheduleProvider:
    """Вернуть экземпляр провайдера по его коду.

    Args:
        provider_code: Код провайдера (findsport, lundapadel, reservi, vivacrm, yclients).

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
    "LundaPadelProvider",
    "ReserviProvider",
    "VivaCrmProvider",
    "YclientsProvider",
    "get_provider",
]
