"""Сбор поведенческих данных: определение посетителя, фильтры и запись.

Все функции безопасны для вызова из middleware и вьюх: ошибки записи не
должны ломать ответ пользователю. Запись идёт только после согласия на cookie
и только для людей (боты, статика, API и служебные маршруты пропускаются).
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import re
import secrets
from datetime import datetime, timedelta
from typing import Any, Final, cast
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import F, Max
from django.http import HttpRequest, HttpResponse
from django.urls import Resolver404, ResolverMatch, resolve
from django.utils import timezone
from loguru import logger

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

#: Пауза, после которой следующее действие начинает новый визит.
VISIT_IDLE_GAP: Final = timedelta(minutes=30)
#: Предел запросов heartbeat и событий с одного адреса: защита базы от потока.
MAX_REQUESTS_PER_MINUTE: Final = 240
#: Отдельный предел для новых гостей и первых страниц: защита от накрутки.
MAX_NEW_VISITORS_PER_MINUTE: Final = 30
RATE_KEY_SECONDS: Final = 90

#: ``<title>`` стоит в начале страницы, весь HTML не просматриваем.
TITLE_SCAN_BYTES: Final = 8192
_TITLE_RE: Final = re.compile(rb"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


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


def _over_limit(request: HttpRequest, kind: str, limit: int) -> bool:
    """Увеличить минутный счётчик адреса и сравнить его с пределом.

    Args:
        request: Текущий HTTP-запрос.
        kind: Имя счётчика.
        limit: Разрешённое число запросов за минуту.

    Returns:
        bool: True, если предел превышен.
    """
    minute = int(timezone.now().timestamp() // 60)
    key = f"analytics:rate:{kind}:{hash_ip(client_ip(request))}:{minute}"
    try:
        if cache.add(key, 1, RATE_KEY_SECONDS):
            return limit < 1
        return int(cache.incr(key)) > limit
    except Exception as exc:  # noqa: BLE001 - без кэша статистика продолжает работать
        logger.debug("Analytics: ограничитель недоступен: {}", exc)
        return False


def is_flooding(request: HttpRequest) -> bool:
    """Проверить, превышен ли предел запросов с одного адреса за минуту.

    Запросы, которые создают нового гостя или просмотр, ограничены строже:
    иначе простой скрипт без cookie мог бы накрутить посетителей.

    Args:
        request: Текущий HTTP-запрос.

    Returns:
        bool: True, если запрос нужно отклонить без обращения к базе.
    """
    if _over_limit(request, "all", MAX_REQUESTS_PER_MINUTE):
        return True
    adds_people = request.GET.get("v") == "1" or resolve_visitor_key(request)[1]
    return bool(adds_people) and _over_limit(
        request, "new", MAX_NEW_VISITORS_PER_MINUTE
    )


def page_title(response: HttpResponse) -> str:
    """Взять заголовок страницы из готового HTML.

    Args:
        response: Ответ с HTML-страницей.

    Returns:
        str: Текст ``<title>`` без лишних пробелов или пустая строка.
    """
    match = _TITLE_RE.search(response.content, 0, TITLE_SCAN_BYTES)
    if match is None:
        return ""
    text = html.unescape(match.group(1).decode("utf-8", "ignore"))
    return " ".join(text.split())[:MAX_TITLE_LENGTH]


def view_name_for(match: ResolverMatch | None) -> str:
    """Вернуть имя маршрута для группировки статистики.

    Args:
        match: Результат разбора адреса.

    Returns:
        str: ``namespace:url_name`` или пустая строка.
    """
    if match is None or not match.url_name:
        return ""
    if match.namespace:
        return f"{match.namespace}:{match.url_name}"
    return str(match.url_name)


def external_referer_host(request: HttpRequest, referer: str | None = None) -> str:
    """Вернуть хост внешнего источника перехода.

    Внутренние переходы (тот же хост или домен бренда) не считаются
    источником и возвращают пустую строку.

    Args:
        request: Текущий HTTP-запрос.
        referer: Адрес источника от браузера; без него берётся заголовок Referer.

    Returns:
        str: Хост источника без ``www.`` или пустая строка.
    """
    if referer is None:
        referer = str(request.META.get("HTTP_REFERER", ""))
    raw = referer.strip()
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


def is_service_path(path: str) -> bool:
    """Проверить, что адрес служебный и не является страницей сайта.

    Args:
        path: Путь запроса.

    Returns:
        bool: True для админки, API, статики и технических файлов.
    """
    admin_prefix = f"/{str(getattr(settings, 'ADMIN_URL', 'admin')).strip('/')}/"
    return path.startswith((*SKIP_PATH_PREFIXES, admin_prefix)) or path in SKIP_PATHS


def is_background_request(request: HttpRequest) -> bool:
    """Отличить подгрузку части страницы и предзагрузку от открытия страницы.

    Args:
        request: Текущий HTTP-запрос.

    Returns:
        bool: True для AJAX, prefetch и prerender.
    """
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return True
    purpose = "".join(
        request.headers.get(name, "") for name in ("Sec-Purpose", "Purpose", "X-Moz")
    )
    return "prefetch" in purpose.lower() or "prerender" in purpose.lower()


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
    if is_service_path(request.path) or is_background_request(request):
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
    if getattr(settings, "ANALYTICS_TRACK_STAFF", False):
        return True
    return not (user.is_staff or user.is_superuser)


def touch_presence(
    *,
    visitor_key: str,
    user: Any,
    is_staff: bool,
    path: str,
    title: str,
    device: str,
    increment: bool = False,
    now: datetime | None = None,
) -> None:
    """Продлить открытый визит посетителя или начать новый.

    Обычный случай — один ``UPDATE``. Дополнительные запросы нужны только
    в начале визита.

    Args:
        visitor_key: Ключ посетителя.
        user: Объект пользователя или None для гостя.
        is_staff: Признак сотрудника.
        path: Текущая страница.
        title: Заголовок страницы (пустой не затирает известный при heartbeat).
        device: Тип устройства из ``DeviceKind``.
        increment: Увеличить ли счётчик просмотров визита.
        now: Время события (по умолчанию текущее).
    """
    moment = now or timezone.now()
    day = timezone.localdate(moment)
    page = {
        "current_path": path[:MAX_PATH_LENGTH],
        "current_title": title[:MAX_TITLE_LENGTH],
    }
    updates: dict[str, Any] = {"last_seen": moment, **page}
    if increment:
        updates["pageviews"] = F("pageviews") + 1
    elif not title:
        del updates["current_title"]
    open_visit = Presence.objects.filter(
        visitor_key=visitor_key, day=day, last_seen__gte=moment - VISIT_IDLE_GAP
    )
    if open_visit.update(**updates):
        return

    last_number = Presence.objects.filter(visitor_key=visitor_key, day=day).aggregate(
        last=Max("number")
    )["last"]
    # Соседний запрос мог начать визит, пока мы искали номер. Более поздний
    # поймает ограничение уникальности ниже.
    if open_visit.update(**updates):
        return
    try:
        with transaction.atomic():
            Presence.objects.create(
                visitor_key=visitor_key,
                day=day,
                number=(last_number or 0) + 1,
                user=user,
                is_staff=is_staff,
                first_seen=moment,
                last_seen=moment,
                device=device,
                pageviews=1 if increment else 0,
                **page,
            )
    except IntegrityError:
        # Параллельный запрос успел начать визит — продлеваем его.
        open_visit.update(**updates)


def mark_visit_as_tablet(visitor_key: str) -> None:
    """Исправить устройство сегодняшних визитов iPad.

    iPadOS присылает User-Agent компьютера, поэтому планшет узнаёт только браузер.

    Args:
        visitor_key: Ключ посетителя.
    """
    day = timezone.localdate()
    since = timezone.now() - timedelta(days=1)
    for queryset in (
        Presence.objects.filter(visitor_key=visitor_key, day=day),
        PageView.objects.filter(visitor_key=visitor_key, created_at__gte=since),
    ):
        queryset.filter(device=DeviceKind.DESKTOP).update(device=DeviceKind.TABLET)


def _store_pageview(
    request: HttpRequest, *, path: str, view_name: str, title: str, referer_host: str
) -> str | None:
    """Сохранить просмотр и продлить визит.

    Args:
        request: Текущий запрос посетителя с согласием.
        path: Адрес просмотренной страницы.
        view_name: Имя маршрута.
        title: Заголовок страницы.
        referer_host: Внешний источник перехода.

    Returns:
        str | None: Новый токен cookie посетителя, если его нужно установить.
    """
    user = request.user if request.user.is_authenticated else None
    visitor_key, new_token = resolve_visitor_key(request)
    now = timezone.now()
    device = device_kind(str(request.META.get("HTTP_USER_AGENT", "")))
    is_staff = bool(getattr(user, "is_staff", False))
    PageView.objects.create(
        created_at=now,
        visitor_key=visitor_key,
        user=user,
        is_staff=is_staff,
        path=path[:MAX_PATH_LENGTH],
        view_name=view_name[:200],
        referer_host=referer_host,
        device=device,
        ip_hash=hash_ip(client_ip(request)),
    )
    touch_presence(
        visitor_key=visitor_key,
        user=user,
        is_staff=is_staff,
        path=path,
        title=title,
        device=device,
        increment=True,
        now=now,
    )
    return new_token


def record_pageview(request: HttpRequest, response: HttpResponse) -> bool:
    """Записать просмотр HTML-страницы и продлить визит.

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
    new_token = _store_pageview(
        request,
        path=request.path,
        view_name=view_name_for(getattr(request, "resolver_match", None)),
        title=page_title(response),
        referer_host=external_referer_host(request),
    )
    if new_token is not None:
        set_visitor_cookie(response, new_token)
    return True


def record_client_pageview(
    request: HttpRequest, *, path: str, title: str, referer: str
) -> tuple[bool, str | None]:
    """Записать страницу, которую сервер отдал раньше, чем смог её учесть.

    Так сохраняется первая страница после нажатия «Принять» вместе с источником
    перехода, а также страница, заранее загруженная браузером.

    Args:
        request: Запрос браузера; согласие и посетитель уже проверены.
        path: Адрес открытой страницы.
        title: Заголовок страницы.
        referer: Полный адрес источника из браузера.

    Returns:
        tuple[bool, str | None]: Признак записи и новый токен cookie посетителя.
    """
    if is_service_path(path):
        return False, None
    try:
        match = resolve(path)
    except Resolver404:
        return False, None
    new_token = _store_pageview(
        request,
        path=path,
        view_name=view_name_for(match),
        title=title,
        referer_host=external_referer_host(request, referer),
    )
    return True, new_token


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
        is_staff=bool(getattr(user, "is_staff", False)),
        path=path[:MAX_PATH_LENGTH],
        title="",
        device=device,
        increment=False,
        now=now,
    )
    return True, new_token
