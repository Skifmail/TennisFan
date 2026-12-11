"""Браузерные проверки адаптивности и контраста страниц «CRM-тренировки»."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from mimetypes import guess_type
from os import environ
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import pytest
from django.contrib.staticfiles import finders
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Locator, Route, expect, sync_playwright

from apps.training.models import (
    Coach,
    CoachBillingSettings,
    Training,
    TrainingCRMClient,
    TrainingCRMClientSource,
    TrainingCRMClientStatus,
    TrainingCRMPaymentStatus,
    TrainingCRMSession,
    TrainingCRMSessionStatus,
)
from tests.support.factories import make_user

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.skipif(
        not environ.get("CHAT_BROWSER_EXECUTABLE"),
        reason="Браузер запускается на отдельном этапе CI",
    ),
]


@pytest.fixture
def crm_client_for_admin(client: Client) -> TrainingCRMClient:
    """Создать клиента с контактами и занятием, войти в админку."""
    admin = make_user(
        email="crm-browser@test.local",
        is_staff=True,
        is_superuser=True,
    )
    coach = Coach.objects.create(
        name="Константин Преображенский",
        slug="crm-browser-coach",
        city="Москва",
        phone="+79990001122",
        is_active=True,
    )
    Training.objects.create(
        coach=coach,
        title="Спарринг и техника ударов с задней линии",
        slug="crm-browser-training",
        city="Москва",
        description="Описание программы",
        type_prices={"individual": 3500},
        is_active=True,
    )
    crm_client = TrainingCRMClient.objects.create(
        full_name="Александра Христорождественская",
        assigned_coach=coach,
        source=TrainingCRMClientSource.SITE,
        source_details="Написала в личку после турнира выходного дня",
        status=TrainingCRMClientStatus.ACTIVE,
        phone="+79161234567",
        telegram="@alexandra_long_tennis_handle",
        max_contact="https://max.ru/u/alexandra_tennis",
        email="alexandra.very.long.email.address@example.test",
        city="Москва",
        preferred_location_note="Лужники или Мультиспорт, будни после 19:30",
        next_contact_date=timezone.localdate(),
    )
    TrainingCRMSession.objects.create(
        client=crm_client,
        coach=coach,
        scheduled_at=timezone.now() + timedelta(hours=5),
        duration_minutes=90,
        location_text="Лужники, крытый хард №4",
        price=Decimal("4500.00"),
        payment_status=TrainingCRMPaymentStatus.PAID,
        status=TrainingCRMSessionStatus.CONFIRMED,
    )
    client.force_login(admin)
    return crm_client


def _make_admin_route(client: Client, paths: list[str]) -> Callable[[Route], None]:
    """Подготовить страницы и переводы Django до запуска браузера."""
    documents = {
        path: client.get(path, secure=True)
        for path in [*paths, reverse("admin:jsi18n")]
    }
    assert all(response.status_code == 200 for response in documents.values())

    def serve(route: Route) -> None:
        url = urlsplit(route.request.url)
        if url.netloc != "testserver":
            route.abort()
        elif url.path.startswith("/static/"):
            found = finders.find(url.path.removeprefix("/static/"))
            if isinstance(found, str):
                route.fulfill(
                    body=Path(found).read_bytes(),
                    content_type=guess_type(found)[0] or "application/octet-stream",
                )
            else:
                route.fulfill(status=404)
        elif url.path in documents:
            response = documents[url.path]
            route.fulfill(
                body=response.content,
                content_type=response["Content-Type"],
            )
        else:
            route.fulfill(status=204)

    return serve


@pytest.mark.parametrize("width", [1440, 768, 375])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_training_crm_pages_fit_viewport_and_preserve_contrast(
    client: Client,
    crm_client_for_admin: TrainingCRMClient,
    width: int,
    theme: Literal["light", "dark"],
) -> None:
    """Сводка CRM, база клиентов, карточка 360°, журнал занятий и тарифы не выходят за экран."""
    billing = CoachBillingSettings.load()
    client_card_url = reverse(
        "admin:training_trainingcrmclient_change", args=[crm_client_for_admin.pk]
    )
    pages_to_check = [
        reverse("admin:app_list", kwargs={"app_label": "training"}),
        reverse("admin:training_trainingcrmclient_changelist"),
        client_card_url,
        reverse("admin:training_trainingcrmsession_changelist"),
        reverse("admin:training_coachbillingsettings_change", args=[billing.pk]),
    ]
    serve = _make_admin_route(client, pages_to_check)
    with sync_playwright() as driver:
        browser = driver.chromium.launch(
            executable_path=environ["CHAT_BROWSER_EXECUTABLE"],
            headless=True,
        )
        page = browser.new_page(
            viewport={"width": width, "height": 960},
            java_script_enabled=True,
            color_scheme=theme,
        )
        try:
            page.route("**/*", serve)
            for target_url in pages_to_check:
                page.goto("https://testserver" + target_url)
                overflow = page.evaluate(
                    "document.documentElement.scrollWidth - window.innerWidth"
                )
                assert (
                    overflow <= 0
                ), f"Overflow {overflow}px on {target_url} ({width}px, {theme})"

            # На десктопе сводка CRM должна занимать всю рабочую область, а не узкие 600px Django dashboard
            if width >= 1440:
                hub_url = reverse("admin:app_list", kwargs={"app_label": "training"})
                page.goto("https://testserver" + hub_url)
                shell_width = page.locator(".tcrm-shell").first.bounding_box()
                assert shell_width is not None
                assert (
                    shell_width["width"] >= 980
                ), f"Expected full-width desktop CRM hub, got {shell_width['width']}px"

            # Проверка белого контрастного текста на кнопке звонка в карточке клиента
            page.goto("https://testserver" + client_card_url)
            call_btn = page.locator("a.tcrm-btn--call").first
            expect(call_btn).to_have_css("color", "rgb(255, 255, 255)")
        finally:
            browser.close()


def _box(element: Locator) -> dict[str, float]:
    """Получить координаты видимого элемента."""
    box = element.bounding_box()
    assert box is not None
    return dict(box)


@pytest.mark.parametrize(
    ("width", "layout"),
    [
        (1920, "table"),
        (1440, "wide"),
        (1280, "compact"),
        (1024, "narrow"),
        (768, "narrow"),
        (390, "narrow"),
        (320, "narrow"),
    ],
)
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_training_crm_client_list_layout(
    client: Client,
    crm_client_for_admin: TrainingCRMClient,
    width: int,
    layout: Literal["table", "wide", "compact", "narrow"],
    theme: Literal["light", "dark"],
) -> None:
    """Проверить сетки карточек, длинные значения и действия в строке клиента."""
    TrainingCRMClient.objects.create(
        full_name="Валерия" + "Христорождественская" * 4,
        city="Раменское, Жуковский, Люберцы",
        email="valeria.tennis.training.registration.long.address@example.test",
        source=TrainingCRMClientSource.REFERRAL,
        source_details="Рекомендация после серии клубных турниров в Московской области",
    )
    path = reverse("admin:training_trainingcrmclient_changelist")
    serve = _make_admin_route(client, [path])

    with sync_playwright() as driver:
        browser = driver.chromium.launch(
            executable_path=environ["CHAT_BROWSER_EXECUTABLE"], headless=True
        )
        try:
            page = browser.new_page(
                viewport={"width": width, "height": 960},
                color_scheme=theme,
                is_mobile=width <= 390,
                has_touch=width <= 390,
            )
            page.route("**/*", serve)
            page.goto("https://testserver" + path)
            row = page.locator("#result_list tbody tr").filter(
                has_text=crm_client_for_admin.full_name
            )
            display = "table-row" if layout == "table" else "grid"
            expect(row).to_have_css("display", display)
            assert page.evaluate("document.documentElement.scrollWidth") == width
            overflowing_cells = page.locator("#result_list tbody td").evaluate_all(
                """cells => cells.filter(cell => getComputedStyle(cell).overflowX === 'visible'
                                                && cell.scrollWidth > cell.clientWidth + 1)
                                 .map(cell => cell.className)"""
            )
            assert not overflowing_cells
            if layout == "table":
                return

            name = _box(row.locator(".field-client_card_col"))
            contacts = _box(row.locator(".field-contacts_col"))
            source = _box(row.locator(".field-source_badge_col"))
            coach = _box(row.locator(".field-assigned_coach"))
            sessions = _box(row.locator(".field-sessions_summary_col"))
            status = row.locator(".field-status")
            reminder = row.locator(".field-next_contact_date")
            status_select = status.locator("select")
            date_input = reminder.locator(".vDateField")

            assert name["y"] < contacts["y"]
            if layout == "wide":
                assert contacts["x"] < source["x"] < coach["x"] < sessions["x"]
                assert _box(status)["y"] < contacts["y"]
                assert _box(reminder)["y"] < contacts["y"]
            elif layout == "compact":
                assert name["x"] < coach["x"] < sessions["x"]
                assert coach["y"] < contacts["y"] < _box(status)["y"]
                assert _box(status)["x"] < _box(reminder)["x"]
            else:
                assert contacts["x"] == source["x"] == coach["x"] < sessions["x"]
                assert source["y"] < min(coach["y"], sessions["y"])
                assert _box(status)["width"] == contacts["width"]
                assert _box(reminder)["width"] == contacts["width"]
                assert _box(status_select)["x"] == _box(date_input)["x"]

            # Дата и выбранный статус читаются целиком, а не только не выходят за карточку.
            assert _box(status_select)["width"] >= 160
            assert _box(date_input)["width"] >= 90

            phone = row.locator('a[href="tel:+79161234567"]')
            phone.scroll_into_view_if_needed()
            expect(phone).to_be_in_viewport()
            checkbox = row.locator(".action-select")
            checkbox.check()
            expect(checkbox).to_be_checked()
            status_select.select_option(TrainingCRMClientStatus.PAUSED)
            expect(status_select).to_have_value(TrainingCRMClientStatus.PAUSED)

            date_input.fill("")
            reminder.locator(".datetimeshortcuts a").click()
            expect(date_input).not_to_have_value("")
            reminder.locator(".datetimeshortcuts button").click()
            calendar = page.locator("dialog.calendarbox[open]")
            expect(calendar).to_be_in_viewport()
            calendar_box = _box(calendar)
            assert 0 <= calendar_box["x"] <= width - calendar_box["width"]
            page.keyboard.press("Escape")
            expect(calendar).to_have_count(0)
        finally:
            browser.close()
