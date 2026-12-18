"""Юнит-тесты сбора аналитики: фильтры, посетители, middleware, события."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.utils import timezone

from apps.analytics import tracking
from apps.analytics.middleware import AnalyticsMiddleware
from apps.analytics.models import AnalyticsEvent, DeviceKind, PageView, Presence
from apps.analytics.templatetags.analytics_tags import duration_ru, seconds_ago_ru
from apps.users.models import User

CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/160.0.0.0 Safari/537.36"
)
GOOGLEBOT_UA = (
    "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
)
CUBOT_UA = (
    "Mozilla/5.0 (Linux; Android 10; CUBOT X30) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"
)


class TestUserAgentDetection:
    """Определение ботов и типа устройства по User-Agent."""

    @pytest.mark.parametrize(
        "user_agent",
        [
            GOOGLEBOT_UA,
            "Mozilla/5.0 (compatible; YandexBot/3.0; +http://yandex.com/bots)",
            "Mozilla/5.0 (compatible; SemrushBot/7~bl; +http://www.semrush.com/bot.html)",
            "Python-urllib/3.12",
            "curl/8.5.0",
            "",
        ],
    )
    def test_bots_are_detected(self, user_agent: str) -> None:
        """Поисковые и служебные роботы распознаются как боты."""
        assert tracking.is_bot(user_agent) is True

    @pytest.mark.parametrize("user_agent", [CHROME_UA, CUBOT_UA])
    def test_real_browsers_are_not_bots(self, user_agent: str) -> None:
        """Обычные браузеры и телефоны CUBOT не считаются ботами."""
        assert tracking.is_bot(user_agent) is False

    def test_device_kinds(self) -> None:
        """Тип устройства определяется по User-Agent."""
        assert tracking.device_kind(CHROME_UA) == DeviceKind.DESKTOP
        assert (
            tracking.device_kind(
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)"
            )
            == DeviceKind.MOBILE
        )
        assert (
            tracking.device_kind("Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X)")
            == DeviceKind.TABLET
        )
        assert tracking.device_kind("") == DeviceKind.UNKNOWN


class TestVisitorHelpers:
    """Проверки посетителя, источника и IP-хэша."""

    def test_hash_ip_is_deterministic_and_not_plain(self) -> None:
        """IP хэшируется стабильно и не совпадает с исходной строкой."""
        first = tracking.hash_ip("203.0.113.10")
        second = tracking.hash_ip("203.0.113.10")
        assert first == second
        assert first != "203.0.113.10"
        assert tracking.hash_ip("203.0.113.11") != first
        assert tracking.hash_ip("") == ""

    def test_client_ip_takes_first_forwarded(self) -> None:
        """Из X-Forwarded-For берётся первый адрес."""
        request = RequestFactory().get(
            "/", HTTP_X_FORWARDED_FOR="203.0.113.10, 10.0.1.13"
        )
        assert tracking.client_ip(request) == "203.0.113.10"

    def test_external_referer_host(self) -> None:
        """Внешний источник возвращается, внутренний игнорируется."""
        factory = RequestFactory()
        external = factory.get(
            "/courts/",
            HTTP_REFERER="https://www.google.com/search?q=tennis",
            HTTP_HOST="tennisfan.ru",
        )
        assert tracking.external_referer_host(external) == "google.com"

        internal = factory.get(
            "/courts/",
            HTTP_REFERER="https://tennisfan.ru/tournaments/",
            HTTP_HOST="tennisfan.ru",
        )
        assert tracking.external_referer_host(internal) == ""

        empty = factory.get("/courts/", HTTP_HOST="tennisfan.ru")
        assert tracking.external_referer_host(empty) == ""

    @pytest.mark.django_db
    def test_visitor_key_for_user_and_guest(self) -> None:
        """Авторизованный получает ключ по id, гость — случайный токен в cookie."""
        user = User.objects.create_user(email="analytics-user@test.local", password="x")
        request = RequestFactory().get("/")
        request.user = user
        assert tracking.resolve_visitor_key(request) == (f"u{user.pk}", None)

        guest_request = RequestFactory().get("/")
        guest_request.user = type("Anon", (), {"is_authenticated": False})()
        key, token = tracking.resolve_visitor_key(guest_request)
        assert token is not None and len(token) == 32
        assert key == f"v{token}"

        existing = RequestFactory().get("/")
        existing.COOKIES[tracking.VISITOR_COOKIE_NAME] = "a" * 32
        existing.user = type("Anon", (), {"is_authenticated": False})()
        assert tracking.resolve_visitor_key(existing) == ("v" + "a" * 32, None)


class TestShouldTrackPageView:
    """Фильтр запросов, которые считаются просмотрами страниц."""

    def test_tracks_html_get_200(self) -> None:
        """HTML-страница по GET с кодом 200 отслеживается."""
        request = RequestFactory().get("/courts/")
        response = HttpResponse("<html></html>", content_type="text/html")
        assert tracking.should_track_pageview(request, response, CHROME_UA) is True

    def test_skips_non_html_post_and_errors(self) -> None:
        """POST, JSON, 404 и стриминг не считаются просмотрами."""
        html = HttpResponse("<html></html>", content_type="text/html")
        assert (
            tracking.should_track_pageview(
                RequestFactory().post("/courts/"), html, CHROME_UA
            )
            is False
        )
        get = RequestFactory().get("/api/feedback/unread-count/")
        json_response = HttpResponse("{}", content_type="application/json")
        assert tracking.should_track_pageview(get, json_response, CHROME_UA) is False
        not_found = HttpResponse("<html></html>", status=404, content_type="text/html")
        assert (
            tracking.should_track_pageview(
                RequestFactory().get("/x/"), not_found, CHROME_UA
            )
            is False
        )

    def test_skips_service_paths_and_bots(self) -> None:
        """Админка, статика, API и боты не записываются."""
        response = HttpResponse("<html></html>", content_type="text/html")
        for path in (
            "/admin/login/",
            "/static/js/main.js",
            "/api/feedback/threads/",
            "/health/ready/",
            "/robots.txt",
        ):
            request = RequestFactory().get(path)
            assert tracking.should_track_pageview(request, response, CHROME_UA) is False
        assert (
            tracking.should_track_pageview(
                RequestFactory().get("/courts/"), response, GOOGLEBOT_UA
            )
            is False
        )


@pytest.mark.django_db
class TestRecordPageViewAndMiddleware:
    """Запись просмотров и работа middleware."""

    def test_requires_consent(self) -> None:
        """Без cookie_consent=true просмотр не записывается."""
        request = RequestFactory().get("/courts/", HTTP_USER_AGENT=CHROME_UA)
        request.user = type("Anon", (), {"is_authenticated": False})()
        response = HttpResponse("<html></html>", content_type="text/html")
        with override_settings(ANALYTICS_ENABLED=True, ANALYTICS_REQUIRE_CONSENT=True):
            assert tracking.record_pageview(request, response) is False
        assert PageView.objects.count() == 0

    def test_records_guest_and_sets_visitor_cookie(self) -> None:
        """Гость записывается, получает cookie tf_vid и строку присутствия."""
        request = RequestFactory().get(
            "/courts/", HTTP_USER_AGENT=CHROME_UA, HTTP_REFERER="https://google.com/"
        )
        request.user = type("Anon", (), {"is_authenticated": False})()
        response = HttpResponse("<html></html>", content_type="text/html")
        with override_settings(
            ANALYTICS_ENABLED=True,
            ANALYTICS_REQUIRE_CONSENT=False,
            SITE_DOMAIN="tennisfan.ru",
        ):
            assert tracking.record_pageview(request, response) is True

        view = PageView.objects.get()
        assert view.path == "/courts/"
        assert view.user is None
        assert view.referer_host == "google.com"
        assert view.device == DeviceKind.DESKTOP
        assert tracking.VISITOR_COOKIE_NAME in response.cookies
        presence = Presence.objects.get()
        assert presence.visitor_key == view.visitor_key
        assert presence.pageviews == 1
        assert presence.user is None

    def test_records_authenticated_user_and_skips_staff_by_default(self) -> None:
        """Обычный пользователь пишется с ключом u<id>, сотрудник пропускается."""
        user = User.objects.create_user(
            email="analytics-player@test.local", password="x"
        )
        request = RequestFactory().get("/courts/", HTTP_USER_AGENT=CHROME_UA)
        request.user = user
        response = HttpResponse("<html></html>", content_type="text/html")
        with override_settings(ANALYTICS_ENABLED=True, ANALYTICS_REQUIRE_CONSENT=False):
            assert tracking.record_pageview(request, response) is True
        view = PageView.objects.get()
        assert view.user == user
        assert view.visitor_key == f"u{user.pk}"
        assert tracking.VISITOR_COOKIE_NAME not in response.cookies

        staff = User.objects.create_user(
            email="analytics-staff@test.local", password="x", is_staff=True
        )
        staff_request = RequestFactory().get("/courts/", HTTP_USER_AGENT=CHROME_UA)
        staff_request.user = staff
        with override_settings(ANALYTICS_ENABLED=True, ANALYTICS_REQUIRE_CONSENT=False):
            assert tracking.record_pageview(staff_request, response) is False
        assert PageView.objects.count() == 1

    def test_middleware_never_breaks_response_and_updates_presence(self) -> None:
        """Middleware пишет просмотр, а ошибка записи не ломает ответ."""
        user = User.objects.create_user(email="analytics-mw@test.local", password="x")
        request = RequestFactory().get("/tournaments/", HTTP_USER_AGENT=CHROME_UA)
        request.user = user
        response = HttpResponse("<html></html>", content_type="text/html")
        middleware = AnalyticsMiddleware(lambda req: response)

        with override_settings(ANALYTICS_ENABLED=True, ANALYTICS_REQUIRE_CONSENT=False):
            result = middleware(request)
            second_request = RequestFactory().get("/courts/", HTTP_USER_AGENT=CHROME_UA)
            second_request.user = user
            middleware(second_request)

        assert result is response
        assert PageView.objects.filter(user=user).count() == 2
        presence = Presence.objects.get(visitor_key=f"u{user.pk}")
        assert presence.pageviews == 2
        assert presence.current_path == "/courts/"

        # Сбой записи не должен превращаться в исключение наружу.
        broken_request = RequestFactory().get(
            "/tournaments/", HTTP_USER_AGENT=CHROME_UA
        )
        broken_request.user = user
        with override_settings(ANALYTICS_ENABLED=True, ANALYTICS_REQUIRE_CONSENT=False):
            with pytest.MonkeyPatch.context() as patch:

                def boom(**kwargs: object) -> None:
                    raise RuntimeError("boom")

                patch.setattr(tracking, "touch_presence", boom)
                assert middleware(broken_request) is response


@pytest.mark.django_db
class TestRecordEvent:
    """Запись пользовательских событий интерфейса."""

    def test_valid_and_invalid_event_names(self) -> None:
        """Корректное имя события пишется, некорректное отклоняется."""
        request = RequestFactory().get("/courts/", HTTP_USER_AGENT=CHROME_UA)
        request.user = type("Anon", (), {"is_authenticated": False})()
        with override_settings(ANALYTICS_ENABLED=True, ANALYTICS_REQUIRE_CONSENT=False):
            recorded, token = tracking.record_event(request, "click:signup", "/courts/")
            assert recorded is True
            assert token is not None
            rejected, _ = tracking.record_event(request, "плохое имя!", "/courts/")
            assert rejected is False
        assert AnalyticsEvent.objects.count() == 1
        event = AnalyticsEvent.objects.get()
        assert event.name == "click:signup"
        assert event.path == "/courts/"
        assert Presence.objects.filter(visitor_key=event.visitor_key).exists()

    def test_requires_consent(self) -> None:
        """Без согласия событие не пишется."""
        request = RequestFactory().get("/courts/", HTTP_USER_AGENT=CHROME_UA)
        request.user = type("Anon", (), {"is_authenticated": False})()
        with override_settings(ANALYTICS_ENABLED=True, ANALYTICS_REQUIRE_CONSENT=True):
            recorded, _ = tracking.record_event(request, "click:signup", "/courts/")
        assert recorded is False
        assert AnalyticsEvent.objects.count() == 0


class TestPresenceTimings:
    """Свойства Presence и шаблонные фильтры длительностей."""

    @pytest.mark.django_db
    def test_presence_duration_and_idle(self) -> None:
        """Длительность сессии и простой считаются в секундах."""
        now = timezone.now()
        presence = Presence.objects.create(
            visitor_key="v" + "b" * 32,
            first_seen=now - timedelta(seconds=125),
            last_seen=now - timedelta(seconds=5),
        )
        assert presence.duration_seconds == 120
        assert presence.idle_seconds >= 4

    def test_template_filters(self) -> None:
        """Фильтры форматируют секунды по-русски."""
        assert duration_ru(0) == "0 с"
        assert duration_ru(45) == "45 с"
        assert duration_ru(125) == "2 мин 5 с"
        assert duration_ru(120) == "2 мин"
        assert duration_ru(3720) == "1 ч 2 мин"
        assert duration_ru(90000) == "1 д 1 ч"
        assert seconds_ago_ru(5) == "только что"
        assert seconds_ago_ru(30) == "30 с назад"
        assert seconds_ago_ru(120) == "2 мин назад"
        assert seconds_ago_ru("bad") == "—"
