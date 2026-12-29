"""
Django settings for TennisFan project.
Production-ready configuration.
"""

import atexit
import base64
import hashlib
import os
import shutil
import sys
import tempfile
from datetime import timedelta
from pathlib import Path
from typing import Final

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")
# .env.local с override только в разработке, чтобы не затирать переменные из Dokploy/systemd на сервере
if os.environ.get("DEBUG", "False").strip().lower() == "true":
    load_dotenv(BASE_DIR / ".env.local", override=True)

# ------------------------------------------------------------------------------
# CORE
# ------------------------------------------------------------------------------

DEBUG = os.environ.get("DEBUG", "False") == "True"
# manage.py test передаёт «test» в argv; pytest — нет, иначе включается manifest staticfiles.
_TEST_RUNNER = Path(sys.argv[0]).name
# «python -m pytest» и запуск из редактора видны только по загруженному модулю.
TESTING = (
    "test" in sys.argv
    or _TEST_RUNNER in ("pytest", "py.test")
    or "pytest" in sys.modules
)
PROFILING = os.environ.get("PROFILING", "False") == "True"

SECRET_KEY = os.environ.get("SECRET_KEY")
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = "dev-secret-key-change-in-production"
    else:
        raise ImproperlyConfigured("SECRET_KEY must be set in environment")

# ------------------------------------------------------------------------------
# ALLOWED HOSTS / CSRF
# ------------------------------------------------------------------------------

_allowed = os.environ.get("ALLOWED_HOSTS", "localhost,127.0.0.1")
ALLOWED_HOSTS = [h.strip() for h in _allowed.split(",") if h.strip()]

# Публичный App ID OneSignal. Пустая строка отключает SDK и новые подписки.
ONESIGNAL_APP_ID: Final = os.environ.get(
    "ONESIGNAL_APP_ID", "c6e46e19-f9f8-4df3-b53d-44f49da24af2"
).strip()
# Один проект OneSignal обслуживает только один точный origin (без www по умолчанию).
ONESIGNAL_SITE_ORIGIN: Final = (
    os.environ.get("ONESIGNAL_SITE_ORIGIN", "https://tennisfan.ru").strip().rstrip("/")
)

# Включать после миграций и настройки проверенной идентичности OneSignal.
NOTIFICATION_CENTER_ENABLED: Final = (
    os.environ.get("NOTIFICATION_CENTER_ENABLED", "False").lower() == "true"
)
# Приглашение запускается отдельно после проверки подключения на устройствах.
NOTIFICATION_PROMPT_ENABLED: Final = (
    os.environ.get("NOTIFICATION_PROMPT_ENABLED", "False").lower() == "true"
)
ONESIGNAL_REST_API_KEY: Final = os.environ.get("ONESIGNAL_REST_API_KEY", "")

_csrf = os.environ.get(
    "CSRF_TRUSTED_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000"
)
CSRF_TRUSTED_ORIGINS = [o.strip() for o in _csrf.split(",") if o.strip()]

# На мобильных 403 CSRF часто из‑за кэша страницы (устаревший токен) или из‑за www/non-www.
# Убедитесь, что в CSRF_TRUSTED_ORIGINS есть и https://tennisfan.ru и https://www.tennisfan.ru.

# Дополнительные хосты для бренда TennisTop (через запятую). По умолчанию: tennistop.ru, www.tennistop.ru.
_tennistop_extra = os.environ.get("TENNISTOP_EXTRA_HOSTS", "").strip()
TENNISTOP_EXTRA_HOSTS: list[str] | str | None = (
    _tennistop_extra if _tennistop_extra else None
)

# ------------------------------------------------------------------------------
# SECURITY
# ------------------------------------------------------------------------------

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG

if not DEBUG:
    SECURE_SSL_REDIRECT = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_BROWSER_XSS_FILTER = True
    SECURE_CONTENT_TYPE_NOSNIFF = True

SESSION_COOKIE_AGE = 1209600
SESSION_EXPIRE_AT_BROWSER_CLOSE = False
SESSION_SAVE_EVERY_REQUEST = (
    os.environ.get("SESSION_SAVE_EVERY_REQUEST", "False") == "True"
)

# Лимиты загрузки файлов (админка: основное фото + до 4 фото галереи).
# На файл — до 10 МБ (validate_image_max_2mb); суммарно multipart — до 40 МБ.
DATA_UPLOAD_MAX_MEMORY_SIZE = 40 * 1024 * 1024  # 40 MB
FILE_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024  # 10 MB

# Защита от перебора паролей (админка и вход на сайт)
AXES_FAILURE_LIMIT = 5
AXES_COOLOFF_TIME = timedelta(minutes=5)  # время блокировки после превышения попыток
AXES_LOCKOUT_TEMPLATE = "axes/lockout.html"
AXES_LOCKOUT_URL = None
# Блокируем пару «IP + аккаунт», а не весь IP: иначе пять чужих ошибок
# в общем офисе или мобильном NAT закрывают вход всем пользователям.
# Вложенный список обязателен: плоский блокирует по IP или по аккаунту отдельно.
AXES_LOCKOUT_PARAMETERS = [["ip_address", "username"]]
# За Traefik REMOTE_ADDR одинаков для всех посетителей.
AXES_CLIENT_IP_CALLABLE = "apps.core.client_ip.get_proxy_client_ip"
# Форма входа передаёт email под именем username. Без этой настройки axes ищет
# поле email, пишет неудачи без аккаунта и пара «IP + аккаунт» не срабатывает.
AXES_USERNAME_FORM_FIELD = "username"
# Успешный вход сбрасывает счётчик неудач, чтобы они не копились месяцами.
AXES_RESET_ON_SUCCESS = True

# Опционально: свой путь к админке (в .env задать, напр. ADMIN_URL=manage-secret-xyz)
ADMIN_URL = os.environ.get("ADMIN_URL", "admin").strip("/") or "admin"

# ------------------------------------------------------------------------------
# APPLICATIONS
# ------------------------------------------------------------------------------

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sites",
    "django.contrib.sitemaps",
    "django.contrib.humanize",
    "django.contrib.postgres",
    "django_crontab",
    "django_extensions",
    "storages",
    "axes",
    # Local apps
    "apps.core",
    "apps.analytics",
    "apps.users",
    "apps.notifications",
    "apps.tournaments",
    "apps.clubs",
    "apps.courts",
    "apps.sparring",
    "apps.training",
    "apps.camps",
    "apps.content",
    "apps.comments",
    "apps.chat",
    "apps.subscriptions",
    "apps.payments",
    "apps.legal",
    "apps.navigation",
    "apps.shop",
    "apps.telegram_bot",
    "apps.player_ratings",
    "apps.juniors",
]

# Онлайн-оплата включается отдельно от публичного доступа к детской лиге.
JUNIOR_PAYMENTS_ENABLED = (
    os.environ.get("JUNIOR_PAYMENTS_ENABLED", "False").lower() == "true"
)

if PROFILING and DEBUG:
    INSTALLED_APPS += [
        "debug_toolbar",
        "silk",
    ]

# ------------------------------------------------------------------------------
# MIDDLEWARE
# ------------------------------------------------------------------------------

MIDDLEWARE = [
    "apps.core.health.HealthMiddleware",
    # Один origin OneSignal: www-адреса уводятся на канонический домен.
    # До SecurityMiddleware, чтобы www-хост не зависел от ALLOWED_HOSTS.
    "apps.core.middleware.CanonicalHostMiddleware",
    "apps.core.middleware.ContentSecurityPolicyMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    # После WhiteNoise: статика уже сжата, HTML динамических страниц — нет.
    "django.middleware.gzip.GZipMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.notifications.middleware.PushDeviceLifetimeMiddleware",
    "apps.subscriptions.middleware.FreeSubscriptionMiddleware",
    # Фиксирует реальное время визита авторизованных пользователей с троттлингом и уступкой cron.
    "apps.users.middleware.UserLastSeenMiddleware",
    # После аутентификации: пишет просмотры страниц согласившихся посетителей.
    "apps.analytics.middleware.AnalyticsMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "apps.core.middleware.AdminNoCacheMiddleware",
    "axes.middleware.AxesMiddleware",
    "apps.core.middleware.StartupMiddleware",
]

if PROFILING and DEBUG:
    MIDDLEWARE = [
        "debug_toolbar.middleware.DebugToolbarMiddleware",
        "silk.middleware.SilkyMiddleware",
        *MIDDLEWARE,
    ]
MIDDLEWARE.append("apps.core.middleware.SlowRequestLoggingMiddleware")

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

# ------------------------------------------------------------------------------
# TEMPLATES
# ------------------------------------------------------------------------------

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.users.context_processors.unread_notifications",
                "apps.users.context_processors.nav_event_counters",
                "apps.users.social_context.social_auth",
                "apps.users.social_context.profile_completion",
                "apps.users.context_processors.user_is_coach",
                "apps.navigation.context_processors.nav_menu_items",
                "apps.core.context_processors.telegram_community_url",
                "apps.core.context_processors.footer_social_links",
                "apps.core.context_processors.search_engine_verification",
                "apps.core.context_processors.site_meta",
                "apps.core.context_processors.metrika_goals",
                "apps.core.context_processors.site_branding",
                "apps.core.context_processors.csp_nonce",
                "apps.core.context_processors.support_captcha",
                "apps.core.web_push.web_push_context",
                "apps.core.context_processors.platform_activity_unseen",
                "apps.clubs.context_processors.club_context",
                "apps.juniors.context_processors.junior_context",
            ],
        },
    },
]

# ------------------------------------------------------------------------------
# DATABASE
# ------------------------------------------------------------------------------

if os.environ.get("USE_POSTGRES", "False") == "True":
    required = ["POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD"]
    for var in required:
        if not os.environ.get(var):
            raise ImproperlyConfigured(f"{var} is required when USE_POSTGRES=True")

    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.environ.get("POSTGRES_DB"),
            "USER": os.environ.get("POSTGRES_USER"),
            "PASSWORD": os.environ.get("POSTGRES_PASSWORD"),
            "HOST": os.environ.get("POSTGRES_HOST", "localhost"),
            "PORT": os.environ.get("POSTGRES_PORT", "5432"),
            "CONN_MAX_AGE": int(os.environ.get("CONN_MAX_AGE", "60")),
            "CONN_HEALTH_CHECKS": True,
            "OPTIONS": {
                "connect_timeout": int(os.environ.get("POSTGRES_CONNECT_TIMEOUT", "5")),
            },
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": str(BASE_DIR / "db.sqlite3"),
        }
    }

AUTH_USER_MODEL = "users.User"

AUTHENTICATION_BACKENDS = [
    "axes.backends.AxesStandaloneBackend",
    "django.contrib.auth.backends.ModelBackend",
]

# Валидаторы паролей (в т.ч. для суперпользователя и staff)
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 10},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# ------------------------------------------------------------------------------
# STATIC FILES
# ------------------------------------------------------------------------------

STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

STORAGES = {
    "staticfiles": {
        "BACKEND": (
            "django.contrib.staticfiles.storage.StaticFilesStorage"
            if TESTING
            else "whitenoise.storage.CompressedManifestStaticFilesStorage"
        ),
    }
}

# ------------------------------------------------------------------------------
# MEDIA STORAGE (Spaceweb S3 или локально)
# ------------------------------------------------------------------------------

if TESTING:
    # Тесты никогда не пишут в рабочий бакет и в media/, даже если в .env включён S3.
    STORAGES["default"] = {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    }

    MEDIA_URL = "/media/"
    MEDIA_ROOT = Path(tempfile.mkdtemp(prefix="tennison-test-media-"))
    atexit.register(shutil.rmtree, MEDIA_ROOT, ignore_errors=True)

elif os.environ.get("USE_S3", "False") == "True":
    STORAGES["default"] = {
        "BACKEND": "storages.backends.s3boto3.S3Boto3Storage",
    }

    AWS_ACCESS_KEY_ID = os.environ.get("S3_ACCESS_KEY")
    AWS_SECRET_ACCESS_KEY = os.environ.get("S3_SECRET_KEY")
    AWS_STORAGE_BUCKET_NAME = os.environ.get("S3_BUCKET_NAME")
    AWS_S3_ENDPOINT_URL = os.environ.get("S3_ENDPOINT_URL")
    AWS_S3_REGION_NAME = os.environ.get("S3_REGION", "ru-1")

    AWS_DEFAULT_ACL = "public-read"
    AWS_S3_FILE_OVERWRITE = False
    AWS_QUERYSTRING_AUTH = False
    AWS_S3_OBJECT_PARAMETERS = {
        "CacheControl": "public, max-age=2592000",
    }
    AWS_S3_SIGNATURE_VERSION = "s3v4"
    AWS_S3_ADDRESSING_STYLE = "path"

    # Публичный домен раздачи медиа: CDN или nginx-прокси перед бакетом.
    # s3.regru.cloud отдаёт только HTTP/1.1 и стоит в одной точке, поэтому
    # десятки картинок на странице у пользователей из других регионов грузятся
    # долго. Через CDN/прокси появляются HTTP/2, кэш у пользователя и один
    # TLS-хендшейк на весь сайт.
    # Путь запроса на домене должен повторять ключ объекта: /<ключ> → /<бакет>/<ключ>.
    S3_CUSTOM_DOMAIN = os.environ.get("S3_CUSTOM_DOMAIN", "").strip()
    if S3_CUSTOM_DOMAIN:
        AWS_S3_CUSTOM_DOMAIN = S3_CUSTOM_DOMAIN
        MEDIA_URL = f"https://{S3_CUSTOM_DOMAIN}/"
    else:
        MEDIA_URL = f"{AWS_S3_ENDPOINT_URL}/{AWS_STORAGE_BUCKET_NAME}/"

else:
    STORAGES["default"] = {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    }

    MEDIA_URL = "/media/"
    MEDIA_ROOT = BASE_DIR / "media"
    MEDIA_ROOT.mkdir(parents=True, exist_ok=True)

# ------------------------------------------------------------------------------
# CACHE (Redis optional)
# ------------------------------------------------------------------------------

USE_REDIS = os.environ.get("USE_REDIS", "False") == "True"
REDIS_URL = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/1")
CACHE_KEY_PREFIX = os.environ.get("CACHE_KEY_PREFIX", "tennison")
CACHE_DEFAULT_TIMEOUT = int(os.environ.get("CACHE_DEFAULT_TIMEOUT", "300"))
CACHE_SOCKET_CONNECT_TIMEOUT = float(
    os.environ.get("CACHE_SOCKET_CONNECT_TIMEOUT", "2.0")
)
CACHE_SOCKET_TIMEOUT = float(os.environ.get("CACHE_SOCKET_TIMEOUT", "2.0"))

if USE_REDIS:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REDIS_URL,
            "TIMEOUT": CACHE_DEFAULT_TIMEOUT,
            "KEY_PREFIX": CACHE_KEY_PREFIX,
            "OPTIONS": {
                "socket_connect_timeout": CACHE_SOCKET_CONNECT_TIMEOUT,
                "socket_timeout": CACHE_SOCKET_TIMEOUT,
            },
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "TIMEOUT": CACHE_DEFAULT_TIMEOUT,
            "KEY_PREFIX": CACHE_KEY_PREFIX,
        }
    }

# Сессии храним в базе: выход удаляет запись, и скопированная cookie перестаёт
# работать. Подписанные cookie действуют до конца срока, а кэш вытесняется.
# При необходимости можно явно задать SESSION_ENGINE через env.
SESSION_ENGINE = os.environ.get(
    "SESSION_ENGINE",
    "django.contrib.sessions.backends.db",
)
if SESSION_ENGINE == "django.contrib.sessions.backends.cache":
    SESSION_CACHE_ALIAS = "default"

# ------------------------------------------------------------------------------
# EMAIL
# ------------------------------------------------------------------------------

EMAIL_BACKEND_INNER = os.environ.get(
    "EMAIL_BACKEND",
    (
        "django.core.mail.backends.console.EmailBackend"
        if DEBUG
        else "django.core.mail.backends.smtp.EmailBackend"
    ),
)
# Не допускаем рекурсию, если в env уже указан LoggingEmailBackend.
if EMAIL_BACKEND_INNER == "apps.core.mail.LoggingEmailBackend":
    EMAIL_BACKEND_INNER = (
        "django.core.mail.backends.console.EmailBackend"
        if DEBUG
        else "django.core.mail.backends.smtp.EmailBackend"
    )
EMAIL_BACKEND = "apps.core.mail.LoggingEmailBackend"

EMAIL_HOST = os.environ.get("EMAIL_HOST", "localhost")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "True") == "True"
EMAIL_USE_SSL = os.environ.get("EMAIL_USE_SSL", "False") == "True"
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
# Ограничение ожидания SMTP: без него регистрация могла висеть десятки секунд,
# а пользователь успевал отправить форму повторно.
EMAIL_TIMEOUT = int(os.environ.get("EMAIL_TIMEOUT", "10"))
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "noreply@tennisfan.ru")
USER_NOTIFICATIONS_EMAIL_ENABLED = (
    os.environ.get("USER_NOTIFICATIONS_EMAIL_ENABLED", "True") == "True"
)
ADMIN_NOTIFICATIONS_EMAIL = os.environ.get(
    "ADMIN_NOTIFICATIONS_EMAIL", "admin@tennisfan.ru"
)
STRINGER_APPLICATION_NOTIFICATION_EMAIL = os.environ.get(
    "STRINGER_APPLICATION_NOTIFICATION_EMAIL", "admin@tennisfan.ru"
)
COURT_APPLICATION_NOTIFICATION_EMAIL = os.environ.get(
    "COURT_APPLICATION_NOTIFICATION_EMAIL", "admin@tennisfan.ru"
)
SERVER_EMAIL = DEFAULT_FROM_EMAIL
SUPPORT_EMAIL_TIMEOUT_SECONDS = int(
    os.environ.get("SUPPORT_EMAIL_TIMEOUT_SECONDS", "3")
)

# ------------------------------------------------------------------------------
# TELEGRAM
# ------------------------------------------------------------------------------

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
_telegram_admin_raw = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "")
TELEGRAM_ADMIN_CHAT_ID = _telegram_admin_raw.strip()
# Список chat_id для рассылки уведомлений и поддержки (через запятую в .env)
TELEGRAM_ADMIN_CHAT_IDS = [
    cid.strip() for cid in _telegram_admin_raw.split(",") if cid.strip()
]
TELEGRAM_USER_BOT_TOKEN = os.environ.get("TELEGRAM_USER_BOT_TOKEN", "").strip()
# Без секрета входящий webhook всегда отказывает; команду настройки выполнять отдельно.
TELEGRAM_USER_BOT_WEBHOOK_SECRET = os.environ.get(
    "TELEGRAM_USER_BOT_WEBHOOK_SECRET", ""
).strip()
# Задайте @username бота без запроса getMe к API (удобно при блокировке api.telegram.org).
TELEGRAM_USER_BOT_USERNAME = os.environ.get("TELEGRAM_USER_BOT_USERNAME", "").strip()
TELEGRAM_PRIVATE_COMMUNITY_CHAT_ID = os.environ.get(
    "TELEGRAM_PRIVATE_COMMUNITY_CHAT_ID", ""
).strip()
# Два разных отрицательных ID обязательны для включения подписного доступа.
TELEGRAM_PUBLIC_COMMUNITY_CHAT_ID = os.environ.get(
    "TELEGRAM_PUBLIC_COMMUNITY_CHAT_ID", ""
).strip()
TELEGRAM_PRIVATE_CHAT_ACCESS_ENABLED: Final = os.environ.get(
    "TELEGRAM_PRIVATE_CHAT_ACCESS_ENABLED", "False"
).strip().lower() in ("1", "true", "yes", "on")
# Публичная ссылка на открытое сообщество TennisFan в Telegram (при открытых группах)
TELEGRAM_PUBLIC_COMMUNITY_URL = (
    os.environ.get("TELEGRAM_PUBLIC_COMMUNITY_URL", "https://t.me/TennisFanu").strip()
    or "https://t.me/TennisFanu"
)
TELEGRAM_BOT_SITE_BASE_URL = (
    os.environ.get("TELEGRAM_BOT_SITE_BASE_URL", "").strip().rstrip("/")
)
# Исходящий прокси только для Telegram Bot API (если api.telegram.org недоступен напрямую).
TELEGRAM_API_PROXY_URL = os.environ.get("TELEGRAM_API_PROXY_URL", "").strip()
# Глобально отключить исходящие запросы к Telegram Bot API (боты, уведомления, webhooks-команда).
# При False токены могут оставаться в окружении, но сеть к api.telegram.org не используется.
TELEGRAM_ENABLED = os.environ.get("TELEGRAM_ENABLED", "True").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
SITE_URL = os.environ.get("SITE_URL", "").strip()

# ------------------------------------------------------------------------------
# ЮKassa (YooKassa)
# ------------------------------------------------------------------------------
# Идентификатор магазина и секретный ключ из личного кабинета ЮKassa.
# Документация: https://yookassa.ru/developers/payment-acceptance/getting-started/quick-start
YOOKASSA_SHOP_ID = os.environ.get("YOOKASSA_SHOP_ID", "")
YOOKASSA_SECRET_KEY = os.environ.get("YOOKASSA_SECRET_KEY", "")

# ------------------------------------------------------------------------------
# CLUB PAYMENTS ENCRYPTION
# ------------------------------------------------------------------------------
CLUB_PAYMENT_ENCRYPTION_KEY = os.environ.get("CLUB_PAYMENT_ENCRYPTION_KEY", "").strip()
if not CLUB_PAYMENT_ENCRYPTION_KEY and SECRET_KEY:
    # Генерируем детерминированный ключ Fernet из SECRET_KEY,
    # чтобы в dev не требовать отдельной переменной окружения.
    CLUB_PAYMENT_ENCRYPTION_KEY = base64.urlsafe_b64encode(
        hashlib.sha256(SECRET_KEY.encode("utf-8")).digest()
    ).decode("ascii")

# ------------------------------------------------------------------------------
# SITES (для sitemap.xml — домен берётся из модели Site, id=1)
# ------------------------------------------------------------------------------
SITE_ID = 1
# Домен для sitemap (по умолчанию первый из ALLOWED_HOSTS или tennisfan.ru)
SITE_DOMAIN = os.environ.get("SITE_DOMAIN", "").strip() or "tennisfan.ru"
if not SITE_URL:
    SITE_URL = f"https://{SITE_DOMAIN}"

# ------------------------------------------------------------------------------
# Верификация в поисковиках (Google Search Console, Yandex Webmaster)
# ------------------------------------------------------------------------------
# Коды из интерфейсов верификации — подставляются в <meta> в base.html.
# Не заданы — теги не выводятся.
GOOGLE_SITE_VERIFICATION = os.environ.get("GOOGLE_SITE_VERIFICATION", "").strip()
YANDEX_VERIFICATION = os.environ.get("YANDEX_VERIFICATION", "").strip()

# ------------------------------------------------------------------------------
# АНАЛИТИКА: Яндекс.Метрика
# ------------------------------------------------------------------------------
# ID счётчика. Пусто или 0 — счётчик не подключается (local/dev/staging).
# В base.html счётчик грузится только после согласия пользователя на cookie.
_yandex_metrika_raw = os.environ.get("YANDEX_METRIKA_ID", "").strip()
YANDEX_METRIKA_ID: Final = (
    int(_yandex_metrika_raw)
    if _yandex_metrika_raw.isdigit() and int(_yandex_metrika_raw) > 0
    else 0
)

# ------------------------------------------------------------------------------
# YANDEX MAPS / GEOCODER
# ------------------------------------------------------------------------------

# Эти настройки читаются в courts.admin/_get_geocoder_api_key и courts.geocoder.
# В продакшене ключи передаются через переменные окружения:
#   YANDEX_MAPS_API_KEY
#   YANDEX_GEOCODER_API_KEY
#   YANDEX_GEOCODER_REFERER
#
# Здесь мы просто прокидываем их в Django settings, чтобы getattr(settings, ...)
# возвращал корректные значения.
YANDEX_MAPS_API_KEY = os.environ.get("YANDEX_MAPS_API_KEY", "")
YANDEX_GEOCODER_API_KEY = os.environ.get("YANDEX_GEOCODER_API_KEY", "")
YANDEX_GEOCODER_REFERER = os.environ.get("YANDEX_GEOCODER_REFERER", "")
# Отдельный ключ сервиса Яндекса «API Поиска по организациям» (search-maps.yandex.ru).
# Ключи SmartCaptcha для формы поддержки. Пока оба не заданы,
# капча выключена и работают honeypot и лимит частоты отправок.
YANDEX_SMARTCAPTCHA_SITE_KEY = os.environ.get(
    "YANDEX_SMARTCAPTCHA_SITE_KEY", ""
).strip()
YANDEX_SMARTCAPTCHA_SECRET_KEY = os.environ.get(
    "YANDEX_SMARTCAPTCHA_SECRET_KEY", ""
).strip()

# Ключи Геокодера и JS API Карт к нему НЕ подходят.
YANDEX_SEARCH_API_KEY = os.environ.get("YANDEX_SEARCH_API_KEY", "")

# ------------------------------------------------------------------------------
# 2GIS PLACES API (автопоиск кортов и клубов по городам)
# ------------------------------------------------------------------------------
# Ключ из личного кабинета platform.2gis.ru (доступен бесплатный демо-ключ на 30 дней).
TWOGIS_API_KEY = os.environ.get("TWOGIS_API_KEY", "")

# ------------------------------------------------------------------------------
# GIGACHAT (AI Studio aistudio.giga.chat / Сбер OAuth / Cloud.ru)
# ------------------------------------------------------------------------------
# Режим 1 (рекомендуемый — AI Studio, ключ вида aisk_...):
#   Достаточно задать один GIGACHAT_API_KEY; URL и модель подставятся автоматически
#   (https://api.aistudio.giga.chat/v1/chat/completions и GigaChat-4-37B-A4B).
# Режим 2 (старый GigaChat API с OAuth2):
#   GIGACHAT_AUTH_KEY (+ опционально GIGACHAT_SCOPE=GIGACHAT_API_PERS).
GIGACHAT_API_KEY = os.environ.get("GIGACHAT_API_KEY", "").strip()
GIGACHAT_AUTH_KEY = os.environ.get("GIGACHAT_AUTH_KEY", "").strip()
GIGACHAT_SCOPE = os.environ.get("GIGACHAT_SCOPE", "").strip() or "GIGACHAT_API_PERS"
_gigachat_default_url = (
    "https://api.aistudio.giga.chat/v1/chat/completions"
    if GIGACHAT_API_KEY and not GIGACHAT_AUTH_KEY
    else "https://api.giga.chat/v1/chat/completions"
)
_gigachat_default_model = (
    "GigaChat-4-37B-A4B" if GIGACHAT_API_KEY and not GIGACHAT_AUTH_KEY else "GigaChat"
)
GIGACHAT_API_URL = (
    os.environ.get("GIGACHAT_API_URL", "").strip() or _gigachat_default_url
)
GIGACHAT_MODEL = os.environ.get("GIGACHAT_MODEL", "").strip() or _gigachat_default_model
GIGACHAT_OAUTH_URL = (
    os.environ.get("GIGACHAT_OAUTH_URL", "").strip()
    or "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
)
GIGACHAT_CA_BUNDLE = os.environ.get("GIGACHAT_CA_BUNDLE", "").strip()
_gigachat_verify_raw = os.environ.get("GIGACHAT_VERIFY_SSL", "").strip().lower()
if _gigachat_verify_raw in ("1", "true", "yes"):
    GIGACHAT_VERIFY_SSL: bool | str = GIGACHAT_CA_BUNDLE or True
elif _gigachat_verify_raw in ("0", "false", "no"):
    GIGACHAT_VERIFY_SSL = False
elif GIGACHAT_CA_BUNDLE:
    GIGACHAT_VERIFY_SSL = GIGACHAT_CA_BUNDLE
else:
    # У api.aistudio.giga.chat обычный доверенный SSL-сертификат; у старого ngw.devices.sberbank.ru — Минцифры.
    GIGACHAT_VERIFY_SSL = "aistudio.giga.chat" in GIGACHAT_API_URL

# ------------------------------------------------------------------------------
# CRON
# ------------------------------------------------------------------------------
# В Docker cron-задачи не наследуют env контейнера; cron-run-wrapper.py + cron.env.json
# (см. cron-entrypoint.sh) и вывод в stdout контейнера.
# Явный путь к python обязателен: у cron минимальный PATH, ``env python`` падает.
CRONTAB_COMMAND_PREFIX = f"{sys.executable} {BASE_DIR / 'cron-run-wrapper.py'}"
CRONTAB_COMMAND_SUFFIX = ">> /proc/1/fd/1 2>> /proc/1/fd/2"

CRONJOBS = [
    # Частые периодические задачи (интервал 1, 5, 10, 15 и 30 минут:
    # process_camp_reservations, process_notifications, process_chat_invitations,
    # process_junior_league, notification_queue_status,
    # generate_brackets_past_deadlines, process_tournament_postpayment_window,
    # auto_accept_stale_proposals, process_sparring_responses,
    # sync_court_schedules, sync_private_chat_access) работают в одном прогретом
    # процессе ``run_minute_cron_tasks --loop`` из cron-entrypoint.sh, чтобы не
    # создавать десятки холодных стартов Python/Django и пиков CPU 100% в час.
    ("15 * * * *", "django.core.management.call_command", ["send_camp_reminders"]),
    (
        "20 * * * *",
        "django.core.management.call_command",
        ["send_tournament_callback_reminders"],
    ),
    (
        "0 */6 * * *",
        "django.core.management.call_command",
        ["fan_process_overdue_matches"],
    ),
    (
        "0 */6 * * *",
        "django.core.management.call_command",
        ["olympic_process_overdue_matches"],
    ),
    (
        "0 */6 * * *",
        "django.core.management.call_command",
        ["round_robin_process_overdue_matches"],
    ),
    ("0 3 1 5,10 *", "django.core.management.call_command", ["reset_season_points"]),
    ("0 9 * * *", "django.core.management.call_command", ["send_deadline_reminders"]),
    (
        "5 9 * * *",
        "django.core.management.call_command",
        ["send_sparring_result_reminders"],
    ),
    (
        "30 9 * * *",
        "django.core.management.call_command",
        ["sparring_process_overdue_matches"],
    ),
    (
        "0 8 * * *",
        "django.core.management.call_command",
        ["send_tournament_start_reminders"],
    ),
    ("0 3 1 * *", "django.core.management.call_command", ["monthly_rating_publish"]),
    (
        "0 4 * * *",
        "django.core.management.call_command",
        ["run_recurring_subscription_payments"],
    ),
    # Удаляет из базы записи сессий с истёкшим сроком.
    ("40 4 * * *", "django.core.management.call_command", ["clearsessions"]),
    (
        "5 4 * * *",
        "django.core.management.call_command",
        ["run_recurring_club_fee_payments"],
    ),
    (
        "10 4 * * *",
        "django.core.management.call_command",
        ["run_recurring_club_plan_payments"],
    ),
    (
        "0 10 * * *",
        "django.core.management.call_command",
        ["send_subscription_expiry_reminders"],
    ),
    (
        "0 9 * * *",
        "django.core.management.call_command",
        ["send_club_fee_reminders"],
    ),
    (
        "0 9 * * *",
        "django.core.management.call_command",
        ["send_club_subscription_reminders"],
    ),
    (
        "0 10 * * *",
        "django.core.management.call_command",
        ["send_club_tournament_reminders"],
    ),
    (
        "0 2 * * *",
        "django.core.management.call_command",
        ["suspend_expired_clubs"],
    ),
    (
        "0 3 * * *",
        "django.core.management.call_command",
        ["cleanup_suspended_clubs"],
    ),
    (
        "20 3 * * *",
        "django.core.management.call_command",
        ["detect_court_schedule_sources"],
        {"create": True, "only_without_sources": True, "sync": True},
    ),
    (
        "40 3 * * *",
        "django.core.management.call_command",
        ["cleanup_notification_history"],
    ),
    (
        "45 4 * * *",
        "django.core.management.call_command",
        ["analytics_prune"],
    ),
]

# ------------------------------------------------------------------------------
# АНАЛИТИКА ПОСЕЩЕНИЙ
# ------------------------------------------------------------------------------
# Сбор просмотров и присутствия. В тестах выключен, чтобы не писать в БД.
ANALYTICS_ENABLED = (
    os.environ.get("ANALYTICS_ENABLED", "True").lower() == "true" and not TESTING
)
# Записывать аналитику только после согласия на cookie (cookie_consent=true).
ANALYTICS_REQUIRE_CONSENT = (
    os.environ.get("ANALYTICS_REQUIRE_CONSENT", "True").lower() == "true"
)
# Учитывать ли просмотры сотрудников в статистике.
ANALYTICS_TRACK_STAFF = (
    os.environ.get("ANALYTICS_TRACK_STAFF", "False").lower() == "true"
)
# Окно «онлайн сейчас»: сколько секунд после последнего действия считать активным.
ANALYTICS_ONLINE_WINDOW_SECONDS = int(
    os.environ.get("ANALYTICS_ONLINE_WINDOW_SECONDS", "300")
)
# Сколько дней хранить сырые просмотры и события (дневные срезы остаются навсегда).
ANALYTICS_RETENTION_DAYS = int(os.environ.get("ANALYTICS_RETENTION_DAYS", "90"))
# Сколько часов хранить записи присутствия для расчёта среднего времени сессии.
ANALYTICS_PRESENCE_RETENTION_HOURS = int(
    os.environ.get("ANALYTICS_PRESENCE_RETENTION_HOURS", "48")
)

# Окно актуальности кэша онлайн-расписания кортов (в минутах).
# Слоты, обновлённые раньше этого порога, скрываются на витрине.
COURT_SCHEDULE_FRESHNESS_MINUTES = int(
    os.environ.get("COURT_SCHEDULE_FRESHNESS_MINUTES", "90")
)

# ------------------------------------------------------------------------------
# MISC
# ------------------------------------------------------------------------------

LANGUAGE_CODE = "ru-ru"
TIME_ZONE = "Europe/Moscow"
USE_I18N = True
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "home"
LOGOUT_REDIRECT_URL = "home"

# ------------------------------------------------------------------------------
# LOGGING
# ------------------------------------------------------------------------------
# Вывод в терминал при DEBUG или LOG_TO_CONSOLE=True (для отладки NTRP и др.)
_LOG_TO_CONSOLE = DEBUG or (os.environ.get("LOG_TO_CONSOLE", "False").lower() == "true")
_ROOT_HANDLERS = ["file_info", "file_warnings", "file_errors"]
_APPS_HANDLERS = ["file_info", "file_warnings", "file_errors"]
if _LOG_TO_CONSOLE:
    _ROOT_HANDLERS = _APPS_HANDLERS = [
        "console",
        "file_info",
        "file_warnings",
        "file_errors",
    ]

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {module} {process:d} {thread:d} {message}",
            "style": "{",
            "datefmt": "%Y-%m-%d %H:%M:%S",
        },
        "simple": {
            "format": "{levelname} {message}",
            "style": "{",
        },
    },
    "filters": {
        "require_debug_false": {
            "()": "django.utils.log.RequireDebugFalse",
        },
    },
    "handlers": {
        "file_errors": {
            "level": "ERROR",
            "class": "logging.handlers.TimedRotatingFileHandler",
            "filename": BASE_DIR / "logs" / "django_errors.log",
            "when": "midnight",
            "interval": 1,
            "backupCount": 7,  # Хранить 7 дней
            "formatter": "verbose",
            "encoding": "utf-8",
        },
        "file_warnings": {
            "level": "WARNING",
            "class": "logging.handlers.TimedRotatingFileHandler",
            "filename": BASE_DIR / "logs" / "django_warnings.log",
            "when": "midnight",
            "interval": 1,
            "backupCount": 7,
            "formatter": "verbose",
            "encoding": "utf-8",
        },
        "file_info": {
            "level": "INFO",
            "class": "logging.handlers.TimedRotatingFileHandler",
            "filename": BASE_DIR / "logs" / "django_info.log",
            "when": "midnight",
            "interval": 1,
            "backupCount": 7,
            "formatter": "verbose",
            "encoding": "utf-8",
        },
        # Отдельный журнал входа и регистрации: на сервере удобно смотреть
        # `tail -f /app/logs/django_auth.log`, не листая общий info-лог.
        "file_auth": {
            "level": "INFO",
            "class": "logging.handlers.TimedRotatingFileHandler",
            "filename": BASE_DIR / "logs" / "django_auth.log",
            "when": "midnight",
            "interval": 1,
            "backupCount": 30,
            "formatter": "verbose",
            "encoding": "utf-8",
        },
        "console": {
            "level": "DEBUG" if DEBUG else "INFO",
            "class": "logging.StreamHandler",
            "formatter": "simple",
        },
    },
    "root": {
        "handlers": _ROOT_HANDLERS,
        "level": "INFO",
    },
    "loggers": {
        "django": {
            "handlers": _ROOT_HANDLERS,
            "level": "INFO",
            "propagate": False,
        },
        "django.request": {
            "handlers": ["file_errors"],
            "level": "ERROR",
            "propagate": False,
        },
        "django.security": {
            "handlers": ["file_warnings", "file_errors"],
            "level": "WARNING",
            "propagate": False,
        },
        "apps.tournaments": {
            "handlers": _APPS_HANDLERS,
            "level": "INFO",
            "propagate": False,
        },
        "apps.users": {
            "handlers": _APPS_HANDLERS,
            "level": "INFO",
            "propagate": False,
        },
        # Вход/регистрация идут и в общие файлы (через propagate), и в свой
        # django_auth.log, чтобы на сервере их можно было читать отдельно.
        "apps.users.views": {
            "handlers": ["file_auth"],
            "level": "INFO",
            "propagate": True,
        },
        "apps.sparring": {
            "handlers": _APPS_HANDLERS,
            "level": "INFO",
            "propagate": False,
        },
        "apps.telegram_bot": {
            "handlers": _APPS_HANDLERS,
            "level": "INFO",
            "propagate": False,
        },
        "apps.core": {
            "handlers": _APPS_HANDLERS,
            "level": "INFO",
            "propagate": False,
        },
        "apps.clubs": {
            "handlers": _APPS_HANDLERS,
            "level": "INFO",
            "propagate": False,
        },
    },
}

# Создаем директорию для логов, если её нет
(BASE_DIR / "logs").mkdir(exist_ok=True)

# Городские чаты: Redis обязателен для обмена между процессами.
CHAT_REDIS_URL = os.environ.get("CHAT_REDIS_URL", REDIS_URL)
# В redis-py 8+ socket_timeout по умолчанию равен 5 с и совпадает с
# RedisChannelLayer.brpop_timeout (5 с), из-за чего пустой BZPOPMIN роняет
# WebSocket каждые 5 секунд с TimeoutError. Таймаут чтения обязан быть больше brpop_timeout.
CHAT_REDIS_SOCKET_CONNECT_TIMEOUT = float(
    os.environ.get("CHAT_REDIS_SOCKET_CONNECT_TIMEOUT", "5.0")
)
CHAT_REDIS_SOCKET_TIMEOUT = float(os.environ.get("CHAT_REDIS_SOCKET_TIMEOUT", "15.0"))
# Отказ транспорта чата не снимает HTTP-сайт с маршрутизации.
HEALTHCHECK_CHAT_REDIS = os.environ.get("HEALTHCHECK_CHAT_REDIS", "False") == "True"
CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {
            "hosts": [
                {
                    "address": CHAT_REDIS_URL,
                    "socket_connect_timeout": CHAT_REDIS_SOCKET_CONNECT_TIMEOUT,
                    "socket_timeout": CHAT_REDIS_SOCKET_TIMEOUT,
                }
            ],
            "prefix": "tennison_chat",
        },
    }
}

# Социальный вход включается отдельно для каждого сервиса после регистрации приложения.
# Callback должен точно совпадать с URI в кабинете Яндекс ID / VK ID.
SOCIAL_AUTH_PROVIDERS = {
    key: {
        "enabled": os.environ.get(f"SOCIAL_{key.upper()}_ENABLED", "False").lower()
        == "true",
        "client_id": os.environ.get(f"SOCIAL_{key.upper()}_CLIENT_ID", "").strip(),
        "client_secret": os.environ.get(
            f"SOCIAL_{key.upper()}_CLIENT_SECRET", ""
        ).strip(),
        "redirect_uri": os.environ.get(
            f"SOCIAL_{key.upper()}_REDIRECT_URI", ""
        ).strip(),
    }
    for key in ("yandex", "vk")
}

# Закрытые фотографии детей не попадают в публичное медиа-хранилище.
JUNIOR_PRIVATE_MEDIA_ROOT = Path(
    os.environ.get(
        "JUNIOR_PRIVATE_MEDIA_ROOT", str(BASE_DIR / "private_media" / "juniors")
    )
)

# Скриншоты поддержки доступны только через проверяющий права маршрут.
SUPPORT_PRIVATE_MEDIA_ROOT = Path(
    os.environ.get(
        "SUPPORT_PRIVATE_MEDIA_ROOT", str(BASE_DIR / "private_media" / "support")
    )
)
