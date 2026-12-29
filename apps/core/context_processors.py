"""
Context processors for core app.
"""

from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache
from django.utils.encoding import iri_to_uri

from .models import FooterSocialLink

PLATFORM_ACTIVITY_UNSEEN_CACHE_PREFIX = "platform_activity_unseen"

FOOTER_SOCIAL_LINKS_CACHE_KEY = "footer_social_links:v2"


def telegram_community_url(request):
    """Добавляет в контекст публичную ссылку на открытое сообщество TennisFan в Telegram."""
    url = getattr(settings, "TELEGRAM_PUBLIC_COMMUNITY_URL", None) or ""
    return {"telegram_community_url": url.strip() or None}


def csp_nonce(request):
    """Передаёт в шаблоны nonce политики Content-Security-Policy запроса."""
    return {"csp_nonce": getattr(request, "csp_nonce", "")}


def support_captcha(request):
    """Передаёт в шаблоны публичный ключ Yandex SmartCaptcha, если она включена."""
    from .support_antispam import support_captcha_site_key

    return {"support_captcha_site_key": support_captcha_site_key()}


def footer_social_links(request):
    """
    Добавляет в контекст список ссылок на соцсети из админки (раздел «Соцсети»).
    Каждый элемент: url, name, icon_url (медиа) или icon_path (static).
    """
    links = cache.get_or_set(
        FOOTER_SOCIAL_LINKS_CACHE_KEY,
        lambda: list(FooterSocialLink.objects.all()),
        timeout=300,
    )
    return {
        "footer_social_links": links,
        "footer_social_has_disclaimer": any(
            getattr(link, "requires_disclaimer", False) for link in links
        ),
    }


def search_engine_verification(request):
    """
    Коды верификации для Google Search Console и Yandex Webmaster.
    Подставляются в <meta> в base.html при наличии в настройках.
    """
    google_tokens = [
        token.strip()
        for token in getattr(settings, "GOOGLE_SITE_VERIFICATION", "").split(",")
        if token.strip()
    ]
    yandex_tokens = [
        token.strip()
        for token in getattr(settings, "YANDEX_VERIFICATION", "").split(",")
        if token.strip()
    ]
    return {
        "google_site_verifications": google_tokens,
        "yandex_verifications": yandex_tokens,
    }


def site_meta(request):
    """
    Основные SEO-переменные сайта.

    Всегда строим canonical от основного домена, чтобы поисковики не считали
    второй домен отдельной копией сайта.
    """
    base_url = getattr(settings, "TELEGRAM_BOT_SITE_BASE_URL", "").strip()
    if not base_url:
        domain = getattr(settings, "SITE_DOMAIN", "tennisfan.ru").strip()
        base_url = f"https://{domain}"
    base_url = base_url.rstrip("/")

    path = request.get_full_path() if request else "/"
    canonical_url = iri_to_uri(f"{base_url}{path}")
    media_url = getattr(settings, "MEDIA_URL", "").strip()
    media_origin = ""
    media_origin_host = ""
    if media_url.startswith("http://") or media_url.startswith("https://"):
        parsed = urlparse(media_url)
        media_origin = f"{parsed.scheme}://{parsed.netloc}"
        media_origin_host = parsed.netloc

    return {
        "site_base_url": base_url,
        "canonical_url": canonical_url,
        "media_origin": media_origin,
        "media_origin_host": media_origin_host,
    }


def metrika_goals(request):
    """Передать в шаблон ID счётчика Метрики и цели из сессии.

    Цели забираются из сессии и сразу очищаются: повторная загрузка страницы
    не отправит ``reachGoal`` дважды.

    Args:
        request: HTTP-запрос с сессией.

    Returns:
        dict: ``yandex_metrika_id`` — ID счётчика (0, если отключён);
        ``metrika_goals`` — список целей для ``reachGoal``.
    """
    import json

    from apps.core.metrika import pop_metrika_goals

    goals = []
    for item in pop_metrika_goals(request):
        entry = {"goal": item.get("goal", ""), "params_json": ""}
        params = item.get("params") or {}
        if params:
            entry["params_json"] = json.dumps(params, ensure_ascii=False)
        goals.append(entry)
    return {
        "yandex_metrika_id": getattr(settings, "YANDEX_METRIKA_ID", 0) or 0,
        "metrika_goals": goals,
    }


def _tennistop_host_set() -> frozenset[str]:
    """Возвращает множество хостов, для которых показывается бренд TennisTop.

    Returns:
        frozenset[str]: Нормализованные имена хостов (нижний регистр).
    """
    extra_raw = getattr(settings, "TENNISTOP_EXTRA_HOSTS", None)
    hosts = {"tennistop.ru", "www.tennistop.ru"}
    if extra_raw:
        if isinstance(extra_raw, str):
            for part in extra_raw.split(","):
                h = part.strip().lower()
                if h:
                    hosts.add(h)
        else:
            for part in extra_raw:
                h = str(part).strip().lower()
                if h:
                    hosts.add(h)
    return frozenset(hosts)


def site_branding(request):
    """Возвращает доменно-зависимый брендинг (логотип, подписи в шапке и футере).

    Args:
        request: HTTP-запрос (для чтения Host). Может быть пустым в редких случаях.

    Returns:
        dict[str, object]: Ключи для шаблонов: пути к логотипу/фавиконку, части текста бренда.
    """
    host = ""
    if request:
        host = (request.get_host() or "").split(":", 1)[0].strip().lower()

    is_tennistop = host in _tennistop_host_set()

    if is_tennistop:
        return {
            "is_tennistop": True,
            "site_logo_path": "images/logo_tennistop.png",
            "site_logo_alt": "TennisTop",
            "site_favicon_path": "images/logo_tennistop.png",
            "site_brand_en_base": "Tennis",
            "site_brand_en_accent": "Top",
            "site_brand_ru_base": "Теннис",
            "site_brand_ru_accent": "Топ",
            "site_brand_copyright": "TennisTop",
            "site_brand_footer_ru": "ТеннисТоп",
        }

    return {
        "is_tennistop": False,
        "site_logo_path": "images/logo.png",
        "site_logo_alt": "TennisFan",
        "site_favicon_path": "images/favicon.png",
        "site_brand_en_base": "Tennis",
        "site_brand_en_accent": "Fan",
        "site_brand_ru_base": "Теннис",
        "site_brand_ru_accent": "Фан",
        "site_brand_copyright": "TennisFan",
        "site_brand_footer_ru": "ТеннисФан",
    }


def platform_activity_unseen(request):
    """Добавить флаг новых событий ленты для индикатора «Панель управления».

    Args:
        request: HTTP-запрос текущей страницы.

    Returns:
        dict[str, bool]: ``platform_activity_unseen`` — True, если есть новые события.
    """
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return {"platform_activity_unseen": False}
    if not (user.is_staff or user.is_superuser):
        return {"platform_activity_unseen": False}

    from apps.core.activity import has_unseen_platform_activity
    from apps.core.models import PlatformActivityEvent

    latest_event_id = (
        PlatformActivityEvent.objects.order_by("-id")
        .values_list("id", flat=True)
        .first()
        or 0
    )
    cache_key = f"{PLATFORM_ACTIVITY_UNSEEN_CACHE_PREFIX}:{user.id}:{latest_event_id}"
    unseen = cache.get(cache_key)
    if unseen is None:
        unseen = has_unseen_platform_activity(user)
        cache.set(cache_key, unseen, timeout=30)
    return {"platform_activity_unseen": unseen}
