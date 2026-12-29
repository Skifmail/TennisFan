"""Сборка политики Content-Security-Policy для HTML-ответов сайта.

Политика использует одноразовый nonce для встроенных ``<script>`` и явный
список разрешённых внешних источников: Yandex (Метрика, Карты, SmartCaptcha),
OneSignal, Google Fonts и Chart.js с jsDelivr. Встроенные обработчики событий
(``onclick`` и т.п.) разрешены отдельной директивой ``script-src-attr``, чтобы
не переписывать сотни шаблонов сразу.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from django.conf import settings

YANDEX_ORIGINS: tuple[str, ...] = (
    "https://*.yandex.ru",
    "https://*.yandex.net",
    "https://*.yandexcloud.net",
    "https://*.yandexcloud.ru",
    "https://yastatic.net",
    "https://*.yastatic.net",
)

ONESIGNAL_ORIGINS: tuple[str, ...] = (
    "https://onesignal.com",
    "https://cdn.onesignal.com",
    "https://*.onesignal.com",
)

VIDEO_FRAME_ORIGINS: tuple[str, ...] = (
    "https://www.youtube.com",
    "https://youtube.com",
    "https://*.youtube.com",
    "https://www.youtube-nocookie.com",
    "https://*.youtube-nocookie.com",
    "https://vk.com",
    "https://*.vk.com",
    "https://vkvideo.ru",
    "https://*.vkvideo.ru",
    "https://rutube.ru",
    "https://*.rutube.ru",
)


def media_origins() -> tuple[str, ...]:
    """Возвращает origin хранилища медиа, если оно отдаётся с другого домена.

    Returns:
        Кортеж из нуля или одного origin вида ``https://host``.
    """
    media_url = str(getattr(settings, "MEDIA_URL", "") or "")
    if not media_url.startswith(("http://", "https://")):
        return ()
    parsed = urlsplit(media_url)
    if not parsed.scheme or not parsed.netloc:
        return ()
    return (f"{parsed.scheme}://{parsed.netloc}",)


def _unique(values: tuple[str, ...] | list[str]) -> list[str]:
    """Убирает дубликаты, сохраняя исходный порядок.

    Args:
        values: Список источников или директив.

    Returns:
        Список без повторяющихся элементов.
    """
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def build_csp_policy(nonce: str) -> str:
    """Формирует значение заголовка Content-Security-Policy.

    Args:
        nonce: Одноразовая метка для текущего ответа.

    Returns:
        Строка политики с директивами через ``; ``.
    """
    media = media_origins()
    script_sources = _unique(
        [
            "'self'",
            f"'nonce-{nonce}'",
            "https://smartcaptcha.cloud.yandex.ru",
            "https://api-maps.yandex.ru",
            "https://cdn.jsdelivr.net",
            *YANDEX_ORIGINS,
            *ONESIGNAL_ORIGINS,
        ]
    )
    style_sources = [
        "'self'",
        "'unsafe-inline'",
        "https://fonts.googleapis.com",
        "https://cdn.jsdelivr.net",
    ]
    image_sources = _unique(
        [
            "'self'",
            "data:",
            "blob:",
            *media,
            *YANDEX_ORIGINS,
            *ONESIGNAL_ORIGINS,
        ]
    )
    connect_sources = _unique(
        [
            "'self'",
            "ws:",
            "wss:",
            *media,
            *YANDEX_ORIGINS,
            *ONESIGNAL_ORIGINS,
        ]
    )
    frame_sources = _unique(
        [
            "'self'",
            "https://smartcaptcha.cloud.yandex.ru",
            *YANDEX_ORIGINS,
            *VIDEO_FRAME_ORIGINS,
        ]
    )

    media_sources = _unique(["'self'", "blob:", *media])

    directives = [
        "default-src 'self'",
        f"script-src {' '.join(script_sources)}",
        "script-src-attr 'unsafe-inline'",
        f"style-src {' '.join(style_sources)}",
        "font-src 'self' data: https://fonts.gstatic.com",
        f"img-src {' '.join(image_sources)}",
        f"media-src {' '.join(media_sources)}",
        f"connect-src {' '.join(connect_sources)}",
        f"frame-src {' '.join(frame_sources)}",
        "worker-src 'self' blob:",
        "manifest-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
    return "; ".join(directives)
