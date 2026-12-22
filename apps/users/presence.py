"""Лёгкий учёт и форматирование времени последнего визита пользователя на платформу.

Архитектура защиты от нагрузки на БД, CPU и пересечений с cron:
1. Поле ``User.last_seen_at`` не имеет вторичного B-tree индекса, поэтому PostgreSQL
   выполняет быстрый HOT-update (Heap-Only Tuple) на месте без перестройки индексов.
2. Проверка актуальности сначала идёт в памяти Python по уже загруженному объекту
   ``request.user`` (0 запросов к SQL и 0 обращений к Redis на 99% кликов).
3. Окно троттлинга выбрано взаимно простым с расписанием cron: базовые ``420`` секунд
   (7 минут) + детерминированный сдвиг ``user_id % 53`` секунд (итого 420..472 сек),
   что исключает синхронные «волны» записей от одновременных посетителей.
4. Фоновые обновления уже активной сессии (моложе 60 минут) откладываются, если текущее
   время попадает в окно запуска задач cron (минуты кратные 5: ``:00, :05, :10, ...``
   или первые 4 секунды любой минуты ``:XX:00..03``). При первом возвращении после
   перерыва > 60 минут запись выполняется сразу, чтобы не потерять одиночный визит.
5. Распределённый ключ ``cache.add`` защищает от параллельных запросов из нескольких
   вкладок/воркеров Gunicorn, а условный ``WHERE`` в SQL страхует при недоступности кэша.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Final, cast

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone
from loguru import logger

# Базовое окно записи в БД: 7 минут (простое число, не кратное 1/5/10/15/20/30/60 мин).
LAST_SEEN_BASE_INTERVAL_SECONDS: Final[int] = 420
# Индивидуальный разброс по ID пользователя (простое число 53: от 0 до 52 сек).
LAST_SEEN_JITTER_MODULO: Final[int] = 53
# Если визит уже обновлялся менее часа назад, не пишем в БД в минуты работы cron.
CRON_DEFER_MAX_STALE_SECONDS: Final[int] = 3600
# Окно отображения статуса «онлайн» (12 минут > макс. троттлинг 472с + 60с уступки cron).
ONLINE_WINDOW_SECONDS: Final[int] = 720

LAST_SEEN_LOCK_PREFIX: Final[str] = "users:last-seen:v1"

RUSSIAN_MONTHS_GENITIVE: Final[tuple[str, ...]] = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)


def _to_localtime(dt: datetime) -> datetime:
    """Привести дату-время к локальному часовому поясу проекта."""
    if timezone.is_aware(dt):
        return cast(datetime, timezone.localtime(dt))
    return dt


def user_throttle_window_seconds(user_id: int) -> int:
    """Рассчитать индивидуальный интервал записи ``last_seen_at`` для пользователя.

    Args:
        user_id: Первичный ключ пользователя.

    Returns:
        Интервал в секундах в диапазоне ``420..472``.
    """
    return LAST_SEEN_BASE_INTERVAL_SECONDS + (
        abs(int(user_id)) % LAST_SEEN_JITTER_MODULO
    )


def is_cron_busy_window(moment: datetime) -> bool:
    """Проверить, совпадает ли момент времени с окном активности cron-процессов.

    Все задачи ``CRONJOBS`` запускаются на минутах, кратных 5 (``0, 5, 10, 15, 20, 30, 40, 45``),
    а минутный цикл ``run_minute_cron_tasks`` стартует в начале минуты.

    Args:
        moment: Проверяемый момент времени.

    Returns:
        ``True``, если фоновую запись лучше отложить до спокойной минуты.
    """
    return (moment.minute % 5 == 0) or (moment.second < 4)


def is_timestamp_online(
    dt: datetime | None,
    *,
    now: datetime | None = None,
) -> bool:
    """Определить, считается ли пользователь «сейчас на сайте» по времени визита.

    Args:
        dt: Время последнего зафиксированного визита.
        now: Опорное текущее время (по умолчанию ``timezone.now()``).

    Returns:
        ``True``, если с момента визита прошло не более ``ONLINE_WINDOW_SECONDS``.
    """
    if dt is None:
        return False
    moment = now or timezone.now()
    return (moment - dt).total_seconds() <= ONLINE_WINDOW_SECONDS


def format_joined_date_ru(dt: datetime | None) -> str:
    """Сформировать человекочитаемую дату регистрации («4 февраля 2026»).

    Args:
        dt: Дата регистрации пользователя или профиля.

    Returns:
        Локализованная строка даты на русском языке либо ``"—"``.
    """
    if dt is None:
        return "—"
    local_dt = _to_localtime(dt)
    month_label = RUSSIAN_MONTHS_GENITIVE[local_dt.month - 1]
    return f"{local_dt.day} {month_label} {local_dt.year}"


def format_last_seen_ru(
    dt: datetime | None,
    *,
    now: datetime | None = None,
) -> str:
    """Сформировать человекочитаемую дату и время последнего визита на сайт.

    Примеры результата:
    - ``"Сегодня в 20:42"``
    - ``"Вчера в 19:15"``
    - ``"18 декабря 2026 в 14:30"``

    Args:
        dt: Время последнего визита.
        now: Опорное текущее время для расчёта «сегодня / вчера».

    Returns:
        Отформатированная строка или пустая строка, если визитов ещё не было.
    """
    if dt is None:
        return ""
    local_dt = _to_localtime(dt)
    local_now = _to_localtime(now or timezone.now())
    time_part = local_dt.strftime("%H:%M")

    target_date = local_dt.date()
    today_date = local_now.date()
    if target_date == today_date:
        return f"Сегодня в {time_part}"
    if target_date == today_date - timedelta(days=1):
        return f"Вчера в {time_part}"

    month_label = RUSSIAN_MONTHS_GENITIVE[local_dt.month - 1]
    return f"{local_dt.day} {month_label} {local_dt.year} в {time_part}"


def touch_user_last_seen(
    user: Any,
    *,
    now: datetime | None = None,
) -> bool:
    """Безопасно обновить ``User.last_seen_at`` с троттлингом и уступкой окнам cron.

    Args:
        user: Экземпляр ``User`` (или ``AnonymousUser``).
        now: Момент времени (по умолчанию ``timezone.now()``).

    Returns:
        ``True``, если было выполнено обновление в БД, иначе ``False``.
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    user_id = getattr(user, "pk", None)
    if not user_id:
        return False

    moment = now or timezone.now()
    window_seconds = user_throttle_window_seconds(int(user_id))
    current_seen: datetime | None = getattr(user, "last_seen_at", None)

    if current_seen is not None:
        age_seconds = (moment - current_seen).total_seconds()
        if age_seconds < window_seconds:
            return False
        if age_seconds < CRON_DEFER_MAX_STALE_SECONDS and is_cron_busy_window(moment):
            return False

    lock_key = f"{LAST_SEEN_LOCK_PREFIX}:{user_id}"
    try:
        if not cache.add(lock_key, 1, timeout=window_seconds):
            return False
    except Exception as exc:  # noqa: BLE001 - сбой кэша не должен ломать запрос
        logger.debug("last_seen cache.add пропущен для user={}: {}", user_id, exc)

    from apps.users.models import User

    cutoff = moment - timedelta(seconds=window_seconds)
    try:
        User.objects.filter(pk=user_id).filter(
            Q(last_seen_at__isnull=True) | Q(last_seen_at__lt=cutoff)
        ).update(last_seen_at=moment)
        user.last_seen_at = moment
        return True
    except Exception as exc:  # noqa: BLE001 - учёт визита никогда не роняет ответ
        logger.debug("Не удалось обновить last_seen_at для user={}: {}", user_id, exc)
        try:
            cache.delete(lock_key)
        except Exception:  # noqa: BLE001
            pass
        return False
