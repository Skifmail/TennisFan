"""Браузерная проверка выбора страны с флагами, синхронизации телефона и автодополнения города."""

from __future__ import annotations

from mimetypes import guess_type
from os import environ
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.staticfiles import finders
from django.test import Client
from django.urls import reverse
from playwright.sync_api import Route, expect, sync_playwright

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.skipif(
        not (environ.get("CHAT_BROWSER_EXECUTABLE") or environ.get("CHAT_E2E_URL")),
        reason="Браузер запускается на отдельном этапе CI",
    ),
]


def test_registration_country_dropdown_syncs_phone_and_international_city_autocomplete(
    client: Client,
) -> None:
    """Выбор страны с поиском и флагами переключает код телефона и фильтрует зарубежные города."""
    auth_html = client.get(reverse("auth"), secure=True).content
    cities_by_minsk = client.get(
        reverse("api_cities"), {"q": "Мин", "country": "BY"}, secure=True
    ).content

    def serve(route: Route) -> None:
        url = urlsplit(route.request.url)
        if url.netloc != "testserver":
            route.abort()
            return
        if url.path.startswith("/static/"):
            found = finders.find(url.path.removeprefix("/static/"))
            if isinstance(found, str):
                route.fulfill(
                    body=Path(found).read_bytes(),
                    content_type=guess_type(found)[0] or "application/octet-stream",
                )
            else:
                route.fulfill(status=404)
            return
        if url.path == "/auth/":
            route.fulfill(body=auth_html, content_type="text/html; charset=utf-8")
            return
        if url.path == "/api/cities/":
            params = parse_qs(url.query)
            if params.get("country") == ["BY"]:
                route.fulfill(
                    body=cities_by_minsk, content_type="application/json; charset=utf-8"
                )
                return
            route.fulfill(body=b"[]", content_type="application/json; charset=utf-8")
            return
        route.fulfill(status=204)

    with sync_playwright() as driver:
        browser = driver.chromium.launch(
            executable_path=environ.get("CHAT_BROWSER_EXECUTABLE"),
            headless=True,
        )
        page = browser.new_page(viewport={"width": 1280, "height": 1000})
        page.route("**/*", serve)
        try:
            page.goto("https://testserver/auth/")

            trigger = page.locator("#field-country .country-select__trigger")
            expect(trigger).to_be_visible()
            expect(trigger.locator(".country-select__label")).to_have_text(
                "Российская Федерация"
            )
            expect(trigger.locator(".iti__ru")).to_be_visible()

            country_box = page.locator("#field-country").bounding_box()
            city_box = page.locator("#field-city").bounding_box()
            assert country_box is not None and city_box is not None
            assert country_box["y"] < city_box["y"]

            expect(page.locator("#field-phone .iti__selected-dial-code")).to_have_text(
                "+7"
            )

            trigger.click()
            search_input = page.locator("#field-country .country-select__search")
            expect(search_input).to_be_visible()
            search_input.fill("Беларусь")
            option_by = page.locator(
                '#field-country .country-select__option[data-value="BY"]'
            )
            expect(option_by).to_be_visible()
            expect(option_by.locator(".iti__by")).to_be_visible()
            option_by.click()

            expect(trigger.locator(".country-select__label")).to_have_text("Беларусь")
            expect(trigger.locator(".iti__by")).to_be_visible()
            expect(page.locator("#field-phone .iti__selected-dial-code")).to_have_text(
                "+375"
            )
            expect(
                page.locator("#field-phone .iti__selected-country .iti__by")
            ).to_be_visible()

            city_input = page.locator("#id_city")
            city_input.fill("Мин")
            suggestion = page.locator(".city-autocomplete__item").first
            expect(suggestion).to_be_visible()
            expect(suggestion).to_contain_text("Минск")
            suggestion.click()
            expect(city_input).to_have_value("Минск")
        finally:
            browser.close()
