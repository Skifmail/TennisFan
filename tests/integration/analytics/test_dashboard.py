"""Интеграционные тесты экрана аналитики и приёмников присутствия/событий."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta

import pytest
from django.test import Client, override_settings
from django.utils import timezone

from apps.analytics.models import AnalyticsEvent, DeviceKind, PageView, Presence
from apps.users.models import User

GUEST_KEY = "v" + "c" * 32


@pytest.fixture(autouse=True)
def analytics_http_settings() -> Iterator[None]:
    """Отключает HTTPS-редирект тестового клиента и задаёт разрешённые хосты."""
    with override_settings(
        SECURE_SSL_REDIRECT=False,
        ALLOWED_HOSTS=["testserver", "tennisfan.ru", "www.tennisfan.ru"],
        SITE_DOMAIN="tennisfan.ru",
    ):
        yield


@pytest.mark.django_db
class TestAnalyticsDashboardAccess:
    """Доступ к экрану аналитики только у администраторов."""

    def test_anonymous_redirected(self, client: Client) -> None:
        """Анонимный посетитель не видит аналитику."""
        response = client.get("/platform/analytics/")
        assert response.status_code == 302

    def test_regular_user_redirected(self, client: Client) -> None:
        """Обычный пользователь получает редирект с сообщением."""
        user = User.objects.create_user(
            email="analytics-regular@test.local", password="x"
        )
        client.force_login(user)
        response = client.get("/platform/analytics/")
        assert response.status_code == 302
        assert response["Location"] == "/"


@pytest.mark.django_db
class TestAnalyticsDashboardContent:
    """Экран показывает онлайн, сводку и разрезы для staff."""

    @pytest.fixture(autouse=True)
    def staff_client(self, client: Client) -> Client:
        """Логинит сотрудника и наполняет аналитику тестовыми данными."""
        self.staff = User.objects.create_user(
            email="analytics-admin@test.local", password="x", is_staff=True
        )
        self.player = User.objects.create_user(
            email="analytics-player2@test.local", password="x"
        )
        now = timezone.now()
        PageView.objects.create(
            created_at=now,
            visitor_key=f"u{self.player.pk}",
            user=self.player,
            path="/courts/",
            view_name="courts:list",
            referer_host="google.com",
            device=DeviceKind.DESKTOP,
        )
        PageView.objects.create(
            created_at=now,
            visitor_key=GUEST_KEY,
            path="/tournaments/",
            device=DeviceKind.MOBILE,
        )
        AnalyticsEvent.objects.create(
            created_at=now, visitor_key=GUEST_KEY, name="click:book", path="/courts/"
        )
        Presence.objects.create(
            visitor_key=GUEST_KEY,
            first_seen=now - timedelta(seconds=90),
            last_seen=now - timedelta(seconds=5),
            current_path="/tournaments/",
            current_title="Турниры",
            device=DeviceKind.MOBILE,
            pageviews=1,
        )
        client.force_login(self.staff)
        return client

    def test_dashboard_renders_online_and_sections(self, staff_client: Client) -> None:
        """Страница отдаёт 200 и содержит онлайн, топы и события."""
        response = staff_client.get("/platform/analytics/")
        assert response.status_code == 200
        html = response.content.decode()
        assert "Поведение посетителей" in html
        assert "Турниры" in html
        assert "/tournaments/" in html
        assert "click:book" in html
        assert "google.com" in html
        online = response.context["online"]
        assert online.total == 1
        assert online.guests == 1
        assert online.registered == 0
        assert "без сотрудников" in html
        assert "данные с " in html
        assert "согласились на cookie" in html
        assert html.count("analytics-chart__item") == 1

    def test_days_filter_and_history(self, staff_client: Client) -> None:
        """Фильтр периода и история посетителя работают."""
        response = staff_client.get(
            "/platform/analytics/", {"days": "7", "visitor": GUEST_KEY}
        )
        assert response.status_code == 200
        assert response.context["selected_days"] == 7
        history = response.context["history_rows"]
        assert [view.path for view in history] == ["/tournaments/"]

        bad = staff_client.get(
            "/platform/analytics/", {"days": "abc", "visitor": "hack"}
        )
        assert bad.status_code == 200
        assert bad.context["selected_days"] == 30
        assert bad.context["history_key"] == ""

    def test_unknown_history_key_is_safe(self, staff_client: Client) -> None:
        """Несуществующий ключ посетителя не ломает страницу."""
        response = staff_client.get("/platform/analytics/", {"visitor": "v" + "f" * 32})
        assert response.status_code == 200
        assert response.context["history_rows"] == []


@pytest.mark.django_db
class TestPresenceEndpoint:
    """Эндпоинт heartbeat для присутствия посетителей."""

    def test_disabled_returns_404(self, client: Client) -> None:
        """При выключенной аналитике эндпоинт отвечает 404."""
        with override_settings(ANALYTICS_ENABLED=False):
            response = client.get("/api/analytics/presence/", {"p": "/courts/"})
        assert response.status_code == 404

    def test_requires_consent(self, client: Client) -> None:
        """Без cookie_consent=true запрос отклоняется и ничего не пишет."""
        with override_settings(ANALYTICS_ENABLED=True, ANALYTICS_REQUIRE_CONSENT=True):
            response = client.get("/api/analytics/presence/", {"p": "/courts/"})
        assert response.status_code == 403
        assert Presence.objects.count() == 0

    def test_guest_heartbeat_creates_presence_and_cookie(self, client: Client) -> None:
        """Гость с согласием получает запись присутствия и cookie tf_vid."""
        client.cookies["cookie_consent"] = "true"
        with override_settings(ANALYTICS_ENABLED=True, ANALYTICS_REQUIRE_CONSENT=True):
            response = client.get(
                "/api/analytics/presence/",
                {"p": "/courts/", "t": "Корты"},
                HTTP_USER_AGENT="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/160.0.0.0",
            )
        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True
        token = client.cookies["tf_vid"].value
        presence = Presence.objects.get()
        assert presence.visitor_key == f"v{token}"
        assert presence.current_path == "/courts/"
        assert presence.current_title == "Корты"
        assert presence.device == DeviceKind.DESKTOP

        with override_settings(ANALYTICS_ENABLED=True, ANALYTICS_REQUIRE_CONSENT=True):
            second = client.get(
                "/api/analytics/presence/",
                {"p": "/tournaments/", "t": "Турниры"},
                HTTP_USER_AGENT="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/160.0.0.0",
                secure=True,
            )
        assert second.status_code == 200
        presence.refresh_from_db()
        assert Presence.objects.count() == 1
        assert presence.current_path == "/tournaments/"

    def test_authenticated_heartbeat_uses_user_key(self, client: Client) -> None:
        """Авторизованный посетитель получает ключ u<id>."""
        user = User.objects.create_user(
            email="analytics-heartbeat@test.local", password="x"
        )
        client.force_login(user)
        client.cookies["cookie_consent"] = "true"
        with override_settings(ANALYTICS_ENABLED=True, ANALYTICS_REQUIRE_CONSENT=True):
            response = client.get(
                "/api/analytics/presence/",
                {"p": "/courts/", "t": "Корты"},
                HTTP_USER_AGENT="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/160.0.0.0",
            )
        assert response.status_code == 200
        presence = Presence.objects.get()
        assert presence.visitor_key == f"u{user.pk}"
        assert presence.user == user

    def test_post_not_allowed(self, client: Client) -> None:
        """POST на heartbeat запрещён."""
        with override_settings(ANALYTICS_ENABLED=True, ANALYTICS_REQUIRE_CONSENT=False):
            response = client.post("/api/analytics/presence/")
        assert response.status_code == 405


@pytest.mark.django_db
class TestEventEndpoint:
    """Эндпоинт пользовательских событий (клики по data-analytics)."""

    def test_valid_event_is_stored(self, client: Client) -> None:
        """Корректное событие сохраняется и возвращает ok."""
        client.cookies["cookie_consent"] = "true"
        with override_settings(ANALYTICS_ENABLED=True, ANALYTICS_REQUIRE_CONSENT=True):
            response = client.get(
                "/api/analytics/event/",
                {"e": "click:book", "p": "/courts/"},
                HTTP_USER_AGENT="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/160.0.0.0",
            )
        assert response.status_code == 200
        assert response.json()["ok"] is True
        event = AnalyticsEvent.objects.get()
        assert event.name == "click:book"
        assert event.path == "/courts/"

    def test_invalid_event_name_returns_400(self, client: Client) -> None:
        """Некорректное имя события отклоняется."""
        client.cookies["cookie_consent"] = "true"
        with override_settings(ANALYTICS_ENABLED=True, ANALYTICS_REQUIRE_CONSENT=True):
            response = client.get(
                "/api/analytics/event/",
                {"e": "плохое имя", "p": "/courts/"},
                HTTP_USER_AGENT="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/160.0.0.0",
            )
        assert response.status_code == 400
        assert response.json()["ok"] is False
        assert AnalyticsEvent.objects.count() == 0
