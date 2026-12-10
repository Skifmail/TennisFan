"""Браузерные проверки адаптивности и контраста страниц «CRM-тренировки»."""

from __future__ import annotations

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
from playwright.sync_api import Route, expect, sync_playwright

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


@pytest.mark.parametrize("width", [1440, 768, 375])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_training_crm_pages_fit_viewport_and_preserve_contrast(
    client: Client,
    width: int,
    theme: Literal["light", "dark"],
) -> None:
    """Сводка CRM, база клиентов, карточка 360°, журнал занятий и тарифы не выходят за экран."""
    admin = make_user(
        email=f"crm-browser-{width}-{theme}@test.local",
        is_staff=True,
        is_superuser=True,
    )
    coach = Coach.objects.create(
        name="Константин Преображенский",
        slug=f"coach-{width}-{theme}",
        city="Москва",
        phone="+79990001122",
        is_active=True,
    )
    Training.objects.create(
        coach=coach,
        title="Спарринг и техника ударов с задней линии",
        slug=f"training-{width}-{theme}",
        city="Москва",
        description="Описание программы",
        type_prices={"individual": 3500},
        is_active=True,
    )
    crm_client = TrainingCRMClient.objects.create(
        full_name="Александра Христорождественская",
        assigned_coach=coach,
        source=TrainingCRMClientSource.TELEGRAM,
        source_details="Написала в личку после турнира выходного дня",
        status=TrainingCRMClientStatus.ACTIVE,
        phone="+79161234567",
        telegram="@alexandra_long_tennis_handle",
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
    billing = CoachBillingSettings.load()

    client.force_login(admin)
    pages_to_check = [
        reverse("admin:app_list", kwargs={"app_label": "training"}),
        reverse("admin:training_trainingcrmclient_changelist"),
        reverse("admin:training_trainingcrmclient_change", args=[crm_client.pk]),
        reverse("admin:training_trainingcrmsession_changelist"),
        reverse("admin:training_coachbillingsettings_change", args=[billing.pk]),
    ]
    documents = {url: client.get(url, secure=True).content for url in pages_to_check}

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
            route.fulfill(
                body=documents[url.path],
                content_type="text/html; charset=utf-8",
            )
        else:
            route.fulfill(status=204)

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
        page.route("**/*", serve)
        try:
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
            client_card_url = reverse(
                "admin:training_trainingcrmclient_change", args=[crm_client.pk]
            )
            page.goto("https://testserver" + client_card_url)
            call_btn = page.locator("a.tcrm-btn--call").first
            expect(call_btn).to_have_css("color", "rgb(255, 255, 255)")
        finally:
            browser.close()
