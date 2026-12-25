"""Антиспам-проверки для формы поддержки и гостевого виджета."""

from __future__ import annotations

import hashlib
from typing import Final

import requests
from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest
from loguru import logger

SUPPORT_RATE_WINDOW_SECONDS: Final = 600
SUPPORT_GUEST_IP_LIMIT: Final = 5
SUPPORT_GUEST_SESSION_LIMIT: Final = 3
SUPPORT_AUTH_IP_LIMIT: Final = 30
SUPPORT_AUTH_USER_LIMIT: Final = 15
SMARTCAPTCHA_VALIDATE_URL: Final = "https://smartcaptcha.cloud.yandex.ru/validate"
SMARTCAPTCHA_TIMEOUT_SECONDS: Final = 3.0
CAPTCHA_ERROR_MESSAGE: Final = "Подтвердите, что вы не робот."
RATE_LIMIT_ERROR_MESSAGE: Final = "Слишком много сообщений. Попробуйте отправить позже."


def get_client_ip(request: HttpRequest) -> str:
    """Вернуть IP клиента с учётом X-Forwarded-For за reverse proxy.

    Args:
        request: HTTP-запрос.

    Returns:
        str: IP-адрес клиента или ``"unknown"``.
    """
    forwarded_for = str(request.META.get("HTTP_X_FORWARDED_FOR") or "").strip()
    if forwarded_for:
        return forwarded_for.split(",")[0].strip() or "unknown"
    remote_addr = str(request.META.get("REMOTE_ADDR") or "").strip()
    return remote_addr or "unknown"


def _hash_value(value: str) -> str:
    """Сократить значение для ключа кэша, не храня IP и сессию открытыми.

    Args:
        value: Исходная строка.

    Returns:
        str: Первые 32 символа SHA-256.
    """
    return hashlib.sha256(value.strip().lower().encode("utf-8")).hexdigest()[:32]


def _rate_limit_buckets(
    request: HttpRequest, *, user_id: int | None, session_key: str
) -> list[tuple[str, int]]:
    """Собрать ключи и лимиты окон частоты для автора обращения.

    Args:
        request: HTTP-запрос.
        user_id: ID авторизованного пользователя или None для гостя.
        session_key: Гостевой ключ сессии поддержки.

    Returns:
        list[tuple[str, int]]: Пары «ключ кэша — максимальное число отправок».
    """
    ip_hash = _hash_value(get_client_ip(request))
    if user_id is not None:
        return [
            (f"support-rl:ip:{ip_hash}", SUPPORT_AUTH_IP_LIMIT),
            (f"support-rl:user:{user_id}", SUPPORT_AUTH_USER_LIMIT),
        ]
    session_hash = _hash_value(session_key or "unknown")
    return [
        (f"support-rl:ip:{ip_hash}", SUPPORT_GUEST_IP_LIMIT),
        (f"support-rl:session:{session_hash}", SUPPORT_GUEST_SESSION_LIMIT),
    ]


def consume_support_rate_limit(
    request: HttpRequest, *, user_id: int | None, session_key: str = ""
) -> bool:
    """Проверить лимит отправок и увеличить счётчики при разрешённой попытке.

    Args:
        request: HTTP-запрос.
        user_id: ID авторизованного пользователя или None для гостя.
        session_key: Гостевой ключ сессии поддержки.

    Returns:
        bool: True, если лимит не превышен.
    """
    buckets = _rate_limit_buckets(request, user_id=user_id, session_key=session_key)
    try:
        for key, limit in buckets:
            if int(cache.get(key) or 0) >= limit:
                return False
        for key, _limit in buckets:
            if cache.add(key, 1, timeout=SUPPORT_RATE_WINDOW_SECONDS):
                continue
            try:
                cache.incr(key)
            except ValueError:
                cache.set(key, 1, timeout=SUPPORT_RATE_WINDOW_SECONDS)
        return True
    except Exception:
        logger.warning("Support rate limit cache unavailable", exc_info=True)
        return True


def support_captcha_site_key() -> str:
    """Вернуть клиентский ключ SmartCaptcha, если интеграция настроена полностью.

    Returns:
        str: Публичный ключ или пустая строка, если капча выключена.
    """
    site_key = str(getattr(settings, "YANDEX_SMARTCAPTCHA_SITE_KEY", "") or "").strip()
    secret_key = str(
        getattr(settings, "YANDEX_SMARTCAPTCHA_SECRET_KEY", "") or ""
    ).strip()
    if site_key and secret_key:
        return site_key
    return ""


def captcha_enabled() -> bool:
    """Проверить, включена ли проверка SmartCaptcha.

    Returns:
        bool: True, если заданы оба ключа SmartCaptcha.
    """
    return bool(support_captcha_site_key())


def verify_smartcaptcha(token: str, *, ip: str) -> bool:
    """Проверить токен Yandex SmartCaptcha на сервере.

    При недоступности сервиса проверка не блокирует пользователя, как
    рекомендовано в документации SmartCaptcha.

    Args:
        token: Одноразовый токен из виджета капчи.
        ip: IP-адрес пользователя.

    Returns:
        bool: True, если проверка пройдена или сервис недоступен.
    """
    if not captcha_enabled():
        return True
    token_value = (token or "").strip()
    if not token_value:
        return False
    secret_key = str(
        getattr(settings, "YANDEX_SMARTCAPTCHA_SECRET_KEY", "") or ""
    ).strip()
    try:
        response = requests.post(
            SMARTCAPTCHA_VALIDATE_URL,
            data={"secret": secret_key, "token": token_value, "ip": ip},
            timeout=SMARTCAPTCHA_TIMEOUT_SECONDS,
        )
    except requests.RequestException:
        logger.warning("SmartCaptcha validation unavailable", exc_info=True)
        return True
    if response.status_code != 200:
        logger.warning(
            "SmartCaptcha validation failed with status {}", response.status_code
        )
        return True
    try:
        payload = response.json()
    except ValueError:
        logger.warning("SmartCaptcha validation returned non-JSON response")
        return True
    if isinstance(payload, dict) and payload.get("status") == "ok":
        return True
    logger.info(
        "SmartCaptcha rejected token: {}",
        payload.get("message") if isinstance(payload, dict) else "",
    )
    return False
