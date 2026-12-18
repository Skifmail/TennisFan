"""Сбор поведенческих данных: определение посетителя, фильтры и запись.

Все функции безопасны для вызова из middleware и вьюх: ошибки записи не
должны ломать ответ пользователю. Запись идёт только после согласия на cookie
и только для людей (боты, статика, API и служебные маршруты пропускаются).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from typing import Any, Final, cast
from urllib.parse import urlparse

from django.conf import settings
from django.db import IntegrityError
from django.db.models import F
from django.http import HttpRequest, HttpResponse
from django.utils import timezone

from apps.analytics.models import AnalyticsEvent, DeviceKind, PageView, Presence

CONSENT_COOKIE_NAME: Final = "cookie_consent"
CONSENT_COOKIE_VALUE: Final = "true"
VISITOR_COOKIE_NAME: Final = "tf_vid"
VISITOR_COOKIE_MAX_AGE: Final = 31_536_000  # 1 год

#: Маршруты, которые не являются просмотрами страниц пользователем.
SKIP_PATH_PREFIXES: Final = (
    "/admin/",
    "/static/",
    "/media/",
    "/health/",
    "/api/",
    "/silk/",
    "/__debug__/",
)
SKIP_PATHS: Final = (
    "/favicon.ico",
    "/robots.txt",
    "/sitemap.xml",
    "/manifest.webmanifest",
    "/OneSignalSDKWorker.js",
    "/sw.js",
)

_VISITOR_TOKEN_RE: Final = re.compile(r"[0-9a-f]{32}")
_EVENT_NAME_RE: Final = re.compile(r"[A-Za-z0-9_.:-]{1,64}")

#: Маркеры поисковых/служебных роботов в User-Agent.
_BOT_RE: Final = re.compile(
    r"(?<!cu)bot(?:[/;\s)]|$)"
    r"|spider|crawler|crawling|slurp"
    r"|yandex\.com/bots|semrush|ahrefs|bingpreview|facebookexternalhit"
    r"|telegrambot|python-urllib|python-requests|curl/|wget/"
    r"|headlesschrome|phantomjs|lighthouse|pagespeed|gtmetrix|pingdom"
    r"|uptimerobot|statuscake|go-http-client|scrapy",
    re.IGNORECASE,
)

MAX_REFERER_HOST_LENGTH: Final = 200
MAX_PATH_LENGTH: Final = 512
MAX_TITLE_LENGTH: Final = 200
MAX_EVENT_META_LENGTH: Final = 500


def analytics_enabled() -> bool:
    """Проверить, включён ли сбор аналитики в настройках.

    Returns:
        bool: True, если запись просмотров и присутствия разрешена.
    """
    return bool(getattr(settings, "ANALYTICS_ENABLED", False))


def consent_granted(request: HttpRequest) -> bool:
    """Проверить согласие пользователя на аналитические cookie.

    Args:
        request: Текущий HTTP-запрос с cookie.

    Returns:
        bool: True, если согласие не требуется или cookie_consent=true.
    """
    if not getattr(settings, "ANALYTICS_REQUIRE_CONSENT", True):
        return True
    return bool(request.COOKIES.get(CONSENT_COOKIE_NAME) == CONSENT_COOKIE_VALUE)


def is_bot(user_agent: str) -> bool:
    """Определить робота по строке User-Agent.

    Args:
        user_agent: Значение заголовка User-Agent.

    Returns:
        bool: True для поисковых и служебных краулеров.
    """
    if not user_agent:
        return True
    return bool(_BOT_RE.search(user_agent))


def device_kind(user_agent: str) -> str:
    """Определить тип устройства по User-Agent.

    Args:
        user_agent: Значение заголовка User-Agent.

    Returns:
        str: Значение из ``DeviceKind`` (mobile/tablet/desktop/unknown).
    """
    ua = user_agent.lower()
    if not ua:
        return cast(str, DeviceKind.UNKNOWN)
    if "ipad" in ua or "tablet" in ua or ("android" in ua and "mobile" not in ua):
        return cast(str, DeviceKind.TABLET)
    if any(
        marker in ua
        for marker in (
            "iphone",
            "ipod",
            "android",
            "mobile",
            "windows phone",
            "opera mini",
        )
    ):
        return cast(str, DeviceKind.MOBILE)
    return cast(str, DeviceKind.DESKTOP)


def client_ip(request: HttpRequest) -> str:
    """Вернуть IP клиента с учётом обратного прокси.

    Args:
        request: Текущий HTTP-запрос.

    Returns:
        str: Первый адрес из X-Forwarded-For или REMOTE_ADDR.
    """
    forwarded = str(request.META.get("HTTP_X_FORWARDED_FOR", "") or "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return str(request.META.get("REMOTE_ADDR", ""))


def hash_ip(ip: str) -> str:
    """Необратимо захешировать IP с солью SECRET_KEY.

    Args:
        ip: IP-адрес клиента.

    Returns:
        str: Усечённый HMAC-SHA256 или пустая строка при отсутствии IP.
    """
    if not ip:
        return ""
    digest = hmac.new(
        settings.SECRET_KEY.encode("utf-8"), ip.encode("utf-8"), hashlib.sha256
    )
    return digest.hexdigest()[:32]


def resolve_visitor_key(request: HttpRequest) -> tuple[str, str | None]:
    """Определить ключ посетителя и, при необходимости, новый cookie-токен.

    Авторизованные пользователи получают ключ ``u<id>`` и не зависят от cookie.
    Гости получают случайный токен в cookie ``tf_vid`` (год жизни).

    Args:
        request: Текущий HTTP-запрос с cookie.

    Returns:
        tuple[str, str | None]: Ключ посетителя и токен для установки cookie.
    """
    user = getattr(request, "user", None)
    if user is not None and user.is_authenticated:
        return f"u{user.pk}", None
    existing = request.COOKIES.get(VISITOR_COOKIE_NAME, "")
    if _VISITOR_TOKEN_RE.fullmatch(existing):
        return f"v{existing}", None
    token = secrets.token_hex(16)
    return f"v{token}", token


def set_visitor_cookie(response: HttpResponse, token: str) -> None:
    """Установить первый-party cookie посетителя на ответ.

    Args:
        response: Ответ, к которому добавляется cookie.
        token: Случайный токен посетителя.
    """
    response.set_cookie(
        VISITOR_COOKIE_NAME,
        token,
        max_age=VISITOR_COOKIE_MAX_AGE,
        path="/",
        httponly=True,
        samesite="Lax",
        secure=not settings.DEBUG,
    )


def view_name_for(request: HttpRequest) -> str:
    """Вернуть имя маршрута запроса для группировки статистики.

    Args:
        request: Запрос с разрешённым ``resolver_match``.

    Returns:
        str: ``namespace:url_name`` или пустая строка.
    """
    match = getattr(request, "resolver_match", None)
    if match is None or not match.url_name:
        return ""
    if match.namespace:
        return f"{match.namespace}:{match.url_name}"
    return str(match.url_name)


def external_referer_host(request: HttpRequest) -> str:
    """Вернуть хост внешнего источника перехода.

    Внутренние переходы (тот же хост или домен бренда) не считаются
    источником и возвращают пустую строку.

    Args:
        request: Текущий HTTP-запрос.

    Returns:
        str: Хост источника без ``www.`` или пустая строка.
    """
    raw = str(request.META.get("HTTP_REFERER", "")).strip()
    if not raw:
        return ""
    host = urlparse(raw).netloc.lower()
    if not host:
        return ""
    host = host.split(":", 1)[0].removeprefix("www.")
    current_host = request.get_host().lower().removeprefix("www.")
    if host == current_host:
        return ""
    site_domain = str(getattr(settings, "SITE_DOMAIN", "")).lower().removeprefix("www.")
    if site_domain and (host == site_domain or host.endswith(f".{site_domain}")):
        return ""
    return host[:MAX_REFERER_HOST_LENGTH]


def should_track_pageview(
    request: HttpRequest, response: HttpResponse, user_agent: str
) -> bool:
    """Проверить, является ли запрос просмотром HTML-страницы человека.

    Args:
        request: Текущий запрос.
        response: Ответ приложения.
        user_agent: Значение заголовка User-Agent.

    Returns:
        bool: True, если просмотр нужно записать.
    """
    if request.method != "GET":
        return False
    if getattr(response, "status_code", 0) != 200:
        return False
    if getattr(response, "streaming", False):
        return False
    content_type = str(response.get("Content-Type", ""))
    if not content_type.startswith("text/html"):
        return False
    path = request.path
    if path.startswith(SKIP_PATH_PREFIXES) or path in SKIP_PATHS:
        return False
    admin_prefix = f"/{str(getattr(settings, 'ADMIN_URL', 'admin')).strip('/')}/"
    if path.startswith(admin_prefix):
        return False
    return not is_bot(user_agent)


def should_track_user(request: HttpRequest) -> bool:
    """Проверить, нужно ли учитывать действия этого пользователя.

    Args:
        request: Текущий запрос с ``user``.

    Returns:
        bool: False для сотрудников, если их активность исключена настройкой.
    """
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return True
    if user.is_staff and not getattr(settings, "ANALYTICS_TRACK_STAFF", False):
        return False
    return True


def touch_presence(
    *,
    visitor_key: str,
    user: Any,
    is_staff: bool,
    path: str,
    title: str,
    device: str,
    increment: bool = False,
    now: Any = None,
) -> None:
    """Обновить или создать запись активной сессии посетителя.

    Args:
        visitor_key: Ключ посетителя.
        user: Объект пользователя или None для гостя.
        is_staff: Признак сотрудника.
        path: Текущая страница.
        title: Заголовок страницы (может быть пустым).
        device: Тип устройства из ``DeviceKind``.
        increment: Увеличить ли счётчик просмотров сессии.
        now: Время события (по умолчанию текущее).
    """
    moment = now or timezone.now()
    updates: dict[str, Any] = {
        "user": user,
        "is_staff": is_staff,
        "last_seen": moment,
        "current_path": path[:MAX_PATH_LENGTH],
        "current_title": title[:MAX_TITLE_LENGTH],
        "device": device,
    }
    if increment:
        updates["pageviews"] = F("pageviews") + 1
    if Presence.objects.filter(visitor_key=visitor_key).update(**updates):
        return
    create_kwargs: dict[str, Any] = {
        "visitor_key": visitor_key,
        "user": user,
        "is_staff": is_staff,
        "first_seen": moment,
        "last_seen": moment,
        "current_path": path[:MAX_PATH_LENGTH],
        "current_title": title[:MAX_TITLE_LENGTH],
        "device": device,
        "pageviews": 1 if increment else 0,
    }
    try:
        Presence.objects.create(**create_kwargs)
    except IntegrityError:
        # Параллельный запрос успел создать строку — повторяем обновление.
        Presence.objects.filter(visitor_key=visitor_key).update(**updates)


def record_pageview(request: HttpRequest, response: HttpResponse) -> bool:
    """Записать просмотр HTML-страницы и обновить присутствие.

    Args:
        request: Текущий запрос (после обработки вьюхой).
        response: Ответ приложения.

    Returns:
        bool: True, если просмотр был записан.
    """
    if not analytics_enabled():
        return False
    user_agent = str(request.META.get("HTTP_USER_AGENT", ""))
    if not should_track_pageview(request, response, user_agent):
        return False
    if not consent_granted(request) or not should_track_user(request):
        return False

    user = getattr(request, "user", None)
    if user is not None and not user.is_authenticated:
        user = None
    visitor_key, new_token = resolve_visitor_key(request)
    now = timezone.now()
    device = device_kind(user_agent)
    path = request.path[:MAX_PATH_LENGTH]
    is_staff = bool(user is not None and user.is_staff)

    PageView.objects.create(
        created_at=now,
        visitor_key=visitor_key,
        user=user,
        is_staff=is_staff,
        path=path,
        view_name=view_name_for(request)[:200],
        referer_host=external_referer_host(request),
        device=device,
        ip_hash=hash_ip(client_ip(request)),
    )
    touch_presence(
        visitor_key=visitor_key,
        user=user,
        is_staff=is_staff,
        path=path,
        title="",
        device=device,
        increment=True,
        now=now,
    )
    if new_token is not None:
        set_visitor_cookie(response, new_token)
    return True


def record_event(
    request: HttpRequest, name: str, path: str, meta: dict[str, Any] | None = None
) -> tuple[bool, str | None]:
    """Записать пользовательское событие (клик, действие интерфейса).

    Args:
        request: Текущий запрос.
        name: Имя события (латиница, цифры, ``_.:-``, до 64 символов).
        path: Страница, на которой произошло событие.
        meta: Дополнительные параметры (усекаются по размеру).

    Returns:
        tuple[bool, str | None]: Признак записи и новый токен cookie посетителя,
        если его нужно установить на ответ.
    """
    if (
        not analytics_enabled()
        or not consent_granted(request)
        or not should_track_user(request)
    ):
        return False, None
    if not _EVENT_NAME_RE.fullmatch(name):
        return False, None

    cleaned_meta: dict[str, Any] = {}
    if meta:
        for key, value in meta.items():
            if isinstance(key, str) and isinstance(value, (str, int, float, bool)):
                cleaned_meta[key[:40]] = (
                    value[:120] if isinstance(value, str) else value
                )
        if len(json.dumps(cleaned_meta, ensure_ascii=False)) > MAX_EVENT_META_LENGTH:
            cleaned_meta = {}

    user = getattr(request, "user", None)
    if user is not None and not user.is_authenticated:
        user = None
    visitor_key, new_token = resolve_visitor_key(request)
    device = device_kind(str(request.META.get("HTTP_USER_AGENT", "")))
    now = timezone.now()

    AnalyticsEvent.objects.create(
        created_at=now,
        visitor_key=visitor_key,
        user=user,
        name=name,
        path=path[:MAX_PATH_LENGTH],
        meta=cleaned_meta,
    )
    touch_presence(
        visitor_key=visitor_key,
        user=user,
        is_staff=bool(user is not None and user.is_staff),
        path=path[:MAX_PATH_LENGTH],
        title="",
        device=device,
        increment=False,
        now=now,
    )
    return True, new_token
