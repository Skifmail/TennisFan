"""Юнит-тесты визитов: длительность, разрывы, нагрузка на БД и фильтр запросов."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from unittest import mock

import pytest
from django.core.cache import cache
from django.db import IntegrityError
from django.http import HttpResponse
from django.test import Client, RequestFactory, override_settings
from zoneinfo import ZoneInfo

from apps.analytics import services, tracking
from apps.analytics.models import DeviceKind, PageView, Presence
from apps.users.models import User

MSK = ZoneInfo("Europe/Moscow")
NOW = datetime(2026, 12, 23, 12, 30, tzinfo=MSK)
GUEST = "v" + "a" * 32
CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/160.0.0.0 Safari/537.36"
)
PRESENCE_URL = "/api/analytics/presence/"


def at(moment: datetime) -> Any:
    """Подменить текущее время Django на указанный момент."""
    return mock.patch("django.utils.timezone.now", return_value=moment)


def touch(moment: datetime, **extra: Any) -> None:
    """Отметить действие гостя в указанный момент."""
    params: dict[str, Any] = {
        "visitor_key": GUEST,
        "user": None,
        "is_staff": False,
        "path": "/courts/",
        "title": "",
        "device": DeviceKind.DESKTOP,
        "now": moment,
    }
    tracking.touch_presence(**{**params, **extra})


@pytest.fixture(autouse=True)
def analytics_settings() -> Any:
    """Включает сбор и очищает кэш ограничителя запросов."""
    cache.clear()
    with override_settings(
        ANALYTICS_ENABLED=True,
        ANALYTICS_REQUIRE_CONSENT=True,
        ANALYTICS_TRACK_STAFF=False,
        SECURE_SSL_REDIRECT=False,
        ALLOWED_HOSTS=["testserver", "tennisfan.ru"],
        SITE_DOMAIN="tennisfan.ru",
    ):
        yield


@pytest.mark.django_db
class TestVisitBoundaries:
    """Визит заканчивается по неактивности и не переходит через полночь."""

    def test_returning_visitor_duration_is_per_visit(self) -> None:
        """Возврат через сутки не превращает 5 минут в несколько дней."""
        for day in (21, 22, 23):
            start = datetime(2026, 12, day, 10, tzinfo=MSK)
            touch(start, increment=True)
            touch(start + timedelta(minutes=5), increment=True)

        with at(NOW):
            assert services.day_stats(NOW.date()).avg_duration_sec == 300
        assert Presence.objects.count() == 3

    def test_gap_splits_visit_and_short_pause_extends_it(self) -> None:
        """Пауза до 30 минут продлевает визит, более длинная начинает новый."""
        touch(NOW, increment=True)
        touch(NOW + timedelta(minutes=29), increment=True)
        touch(NOW + timedelta(minutes=60), increment=True)

        visits = list(Presence.objects.order_by("number"))
        assert [visit.number for visit in visits] == [1, 2]
        assert [visit.pageviews for visit in visits] == [2, 1]
        assert visits[0].duration_seconds == 29 * 60
        assert visits[1].duration_seconds == 0

    def test_midnight_starts_new_visit(self) -> None:
        """Каждый визит принадлежит ровно одним московским суткам."""
        touch(datetime(2026, 12, 22, 23, 55, tzinfo=MSK), increment=True)
        touch(datetime(2026, 12, 23, 0, 5, tzinfo=MSK), increment=True)

        days = Presence.objects.order_by("day").values_list("day", flat=True)
        assert [day.day for day in days] == [22, 23]

    def test_parallel_visit_creation_keeps_single_row(self) -> None:
        """Если строку успел создать соседний запрос, просмотр не теряется."""
        original = Presence.objects.create

        def create_after_rival(**kwargs: Any) -> Presence:
            original(**kwargs)
            raise IntegrityError("duplicate")

        with mock.patch.object(Presence.objects, "create", create_after_rival):
            with mock.patch("apps.analytics.tracking.transaction.atomic"):
                touch(NOW, increment=True)

        assert Presence.objects.get().pageviews == 2

    def test_rival_visit_saved_before_number_lookup_is_extended(self) -> None:
        """Визит, начатый соседним запросом между проверками, не раздваивается."""
        original = Presence.objects.filter
        calls: list[int] = []

        def filter_with_rival(*args: Any, **kwargs: Any) -> Any:
            calls.append(1)
            if len(calls) == 2:
                Presence.objects.create(
                    visitor_key=GUEST, day=NOW.date(), last_seen=NOW, first_seen=NOW
                )
            return original(*args, **kwargs)

        with mock.patch.object(Presence.objects, "filter", filter_with_rival):
            touch(NOW, increment=True)

        assert Presence.objects.get().pageviews == 1


@pytest.mark.django_db
class TestWriteLoad:
    """Запись просмотра и heartbeat укладывается в минимум запросов."""

    def test_repeat_pageview_takes_two_queries(
        self, django_assert_num_queries: Any
    ) -> None:
        """Повторный просмотр — одна вставка и одно обновление визита."""
        request = RequestFactory().get("/courts/", HTTP_USER_AGENT=CHROME_UA)
        request.COOKIES.update({"cookie_consent": "true", "tf_vid": "a" * 32})
        request.user = mock.Mock(is_authenticated=False)
        response = HttpResponse("<title>Корты</title>", content_type="text/html")
        tracking.record_pageview(request, response)
        with django_assert_num_queries(2):
            tracking.record_pageview(request, response)

    def test_heartbeat_takes_one_query(self, django_assert_num_queries: Any) -> None:
        """Heartbeat открытого визита — единственный UPDATE без подсчётов."""
        client = Client(HTTP_USER_AGENT=CHROME_UA)
        client.cookies["cookie_consent"] = "true"
        client.get(PRESENCE_URL, {"p": "/courts/"})
        with django_assert_num_queries(1):
            client.get(PRESENCE_URL, {"p": "/courts/"})

    def test_visit_table_has_no_index_on_changing_columns(self) -> None:
        """Обновляемые поля не индексируются, чтобы PostgreSQL делал HOT-update."""
        changing = {"last_seen", "current_path", "current_title", "pageviews"}
        for name in changing:
            assert Presence._meta.get_field(name).db_index is False

    def test_flood_from_one_address_is_ignored(self) -> None:
        """Поток запросов с одного адреса не доходит до базы."""
        client = Client(HTTP_USER_AGENT=CHROME_UA)
        client.cookies["cookie_consent"] = "true"
        with mock.patch.object(tracking, "MAX_REQUESTS_PER_MINUTE", 2):
            codes = [client.get(PRESENCE_URL, {"p": "/"}).status_code for _ in range(4)]
        assert codes == [200, 200, 429, 429]

    def test_new_visitors_from_one_address_have_lower_limit(self) -> None:
        """Скрипт без cookie не накрутит посетителей, обычный heartbeat проходит."""
        known = Client(HTTP_USER_AGENT=CHROME_UA)
        known.cookies["cookie_consent"] = "true"
        with mock.patch.object(tracking, "MAX_NEW_VISITORS_PER_MINUTE", 2):
            codes = []
            for _ in range(4):
                script = Client(HTTP_USER_AGENT=CHROME_UA)
                script.cookies["cookie_consent"] = "true"
                codes.append(
                    script.get(PRESENCE_URL, {"p": "/about/", "v": "1"}).status_code
                )
            known.cookies["tf_vid"] = "a" * 32
            assert known.get(PRESENCE_URL, {"p": "/about/"}).status_code == 200
        assert codes == [200, 200, 429, 429]
        assert PageView.objects.count() == 2


@pytest.mark.django_db
class TestPageviewFilter:
    """Просмотром считается только открытие страницы человеком."""

    @pytest.mark.parametrize(
        "headers",
        [
            {"X-Requested-With": "XMLHttpRequest"},
            {"Sec-Purpose": "prefetch;prerender"},
            {"Purpose": "prefetch"},
        ],
    )
    def test_partial_and_prefetch_are_not_pageviews(
        self, headers: dict[str, str]
    ) -> None:
        """Подгрузка фильтров и предзагрузка браузером не увеличивают просмотры."""
        request = RequestFactory().get("/courts/", headers=headers)
        response = HttpResponse("<div></div>", content_type="text/html")
        assert tracking.should_track_pageview(request, response, CHROME_UA) is False

    def test_superuser_without_staff_flag_is_not_tracked(self) -> None:
        """Администратор платформы не попадает в статистику при любом флаге."""
        request = RequestFactory().get("/")
        request.user = User(is_superuser=True, is_staff=False)
        assert tracking.should_track_user(request) is False

    def test_title_is_taken_from_html(self) -> None:
        """Заголовок виден в онлайне сразу, без отдельного запроса браузера."""
        response = HttpResponse(
            "<head><title>\n Корты &amp; клубы </title></head>",
            content_type="text/html",
        )
        assert tracking.page_title(response) == "Корты & клубы"
        assert tracking.page_title(HttpResponse("<p>нет</p>")) == ""


@pytest.mark.django_db
class TestClientSideView:
    """Страница, показанная до согласия, учитывается сразу после него."""

    def test_first_page_and_source_are_saved_after_consent(self) -> None:
        """Переход с Яндекса не теряется, когда гость нажал «Принять»."""
        client = Client(HTTP_USER_AGENT=CHROME_UA)
        client.get("/about/", HTTP_REFERER="https://yandex.ru/")
        assert PageView.objects.count() == 0

        client.cookies["cookie_consent"] = "true"
        response = client.get(
            PRESENCE_URL,
            {"p": "/about/", "t": "О нас", "v": "1", "r": "https://yandex.ru/"},
        )

        assert response.status_code == 200
        view = PageView.objects.get()
        assert (view.path, view.referer_host) == ("/about/", "yandex.ru")
        assert Presence.objects.get().pageviews == 1

    @pytest.mark.parametrize("path", ["/нет-такой/", "/admin/", "//evil.example/"])
    def test_unknown_or_service_path_is_rejected(self, path: str) -> None:
        """Чужой адрес из параметра не попадает в список страниц."""
        client = Client(HTTP_USER_AGENT=CHROME_UA)
        client.cookies["cookie_consent"] = "true"
        client.get(PRESENCE_URL, {"p": path, "v": "1"})
        assert PageView.objects.count() == 0

    def test_ipad_hint_fixes_device_of_current_visit(self) -> None:
        """iPad с настольным User-Agent учитывается как планшет."""
        client = Client(HTTP_USER_AGENT=CHROME_UA)
        client.cookies["cookie_consent"] = "true"
        client.get("/about/")
        client.get(PRESENCE_URL, {"p": "/about/", "d": "tablet"})
        client.get("/about/")
        client.get(PRESENCE_URL, {"p": "/about/", "d": "tablet"})
        devices = set(PageView.objects.values_list("device", flat=True))
        assert devices == {DeviceKind.TABLET}
        assert Presence.objects.get().device == DeviceKind.TABLET
