"""Базовый интерфейс и общие утилиты для провайдеров расписания кортов."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Iterable
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

import requests

from ..types import SlotData

if TYPE_CHECKING:
    from apps.courts.models import CourtScheduleSource

DEFAULT_HTTP_TIMEOUT = 20
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_TIME_HHMM_RE = re.compile(r"(?:T|\b)(\d{1,2}):(\d{2})(?::\d{2})?")
_ISO_DURATION_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$")


def iter_dates(date_from: date, date_to: date) -> list[date]:
    """Вернуть список дат включительно от date_from до date_to.

    Args:
        date_from: Начальная дата.
        date_to: Конечная дата.

    Returns:
        list[date]: Отсортированный список дат.
    """
    if date_to < date_from:
        return []
    days_count = (date_to - date_from).days + 1
    return [date_from + timedelta(days=offset) for offset in range(days_count)]


def parse_hhmm_to_minutes(raw: str) -> int | None:
    """Извлечь минуты от полуночи из строки вида «07:30» или ISO-времени.

    Args:
        raw: Строка времени («7:00», «19:30», «2026-12-17T07:30:00+03:00»).

    Returns:
        int | None: Количество минут от 00:00 (0..1439) либо None.
    """
    if not raw:
        return None
    match = _TIME_HHMM_RE.search(str(raw).strip())
    if not match:
        return None
    hours = int(match.group(1))
    minutes = int(match.group(2))
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        return None
    return hours * 60 + minutes


def parse_iso_duration_minutes(raw: str | None) -> int | None:
    """Разобрать длительность ISO-8601 вида «PT2H» или «PT1H30M» в минуты.

    Args:
        raw: Строка длительности ISO-8601.

    Returns:
        int | None: Длительность в минутах либо None, если строка не распознана.
    """
    if not raw:
        return None
    match = _ISO_DURATION_RE.match(str(raw).strip().upper())
    if not match:
        return None
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2) or 0)
    seconds = int(match.group(3) or 0)
    total = hours * 60 + minutes + (seconds // 60)
    return total if total > 0 else None


def to_decimal_price(value: Any) -> Decimal | None:
    """Безопасно преобразовать цену к Decimal с двумя знаками после запятой.

    Args:
        value: Число или строка цены.

    Returns:
        Decimal | None: Положительная цена либо None.
    """
    if value is None or value == "":
        return None
    try:
        dec = Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return dec if dec > 0 else None


def matches_label_filters(
    label: str,
    *,
    include_keywords: Iterable[str] | None = None,
    exclude_keywords: Iterable[str] | None = None,
) -> bool:
    """Проверить название корта/услуги по спискам разрешённых и исключённых слов.

    Args:
        label: Название корта, комнаты или услуги.
        include_keywords: Если задано — строка должна содержать хотя бы одно слово.
        exclude_keywords: Если задано — строка не должна содержать ни одного слова.

    Returns:
        bool: True, если объект проходит фильтрацию.
    """
    normalized = (label or "").strip().lower()
    inc = [str(w).strip().lower() for w in (include_keywords or []) if str(w).strip()]
    exc = [str(w).strip().lower() for w in (exclude_keywords or []) if str(w).strip()]
    if inc and not any(word in normalized for word in inc):
        return False
    if exc and any(word in normalized for word in exc):
        return False
    return True


def compute_continuous_durations(
    starts_minutes: Iterable[int],
    *,
    step_minutes: int,
) -> dict[int, int]:
    """Посчитать непрерывную доступную длительность для каждого стартового слота.

    Args:
        starts_minutes: Набор минут старта свободных ячеек одного корта за день.
        step_minutes: Шаг сетки в минутах (например, 30 или 60).

    Returns:
        dict[int, int]: Словарь ``{start_minute: max_duration_minutes}``.
    """
    step = max(15, int(step_minutes))
    unique_sorted = sorted(set(int(m) for m in starts_minutes))
    if not unique_sorted:
        return {}
    result: dict[int, int] = {}
    # Идём с конца, чтобы за O(n) посчитать длину цепочки подряд идущих ячеек.
    next_start: int | None = None
    next_duration = 0
    for start in reversed(unique_sorted):
        if next_start is not None and next_start - start == step:
            duration = step + next_duration
        else:
            duration = step
        result[start] = duration
        next_start = start
        next_duration = duration
    return result


class BaseScheduleProvider(ABC):
    """Абстрактный провайдер получения свободных слотов корта."""

    provider_code: str = ""
    timeout: int = DEFAULT_HTTP_TIMEOUT

    def create_session(self) -> requests.Session:
        """Создать HTTP-сессию с базовыми заголовками браузера.

        Returns:
            requests.Session: Настроенная HTTP-сессия.
        """
        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": BROWSER_USER_AGENT,
                "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            }
        )
        return session

    @abstractmethod
    def fetch_slots(
        self,
        source: CourtScheduleSource,
        date_from: date,
        date_to: date,
        *,
        session: requests.Session | None = None,
    ) -> list[SlotData]:
        """Загрузить свободные слоты площадки на заданный диапазон дат.

        Args:
            source: Конфигурация источника расписания.
            date_from: Первая дата диапазона (включительно).
            date_to: Последняя дата диапазона (включительно).
            session: Необязательная HTTP-сессия (удобно для пула и тестов).

        Returns:
            list[SlotData]: Список нормализованных свободных слотов.
        """
