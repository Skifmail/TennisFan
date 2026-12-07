"""Браузерные тесты вёрстки, фильтрации и смены статуса в кабинете тренера /training/my/."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from mimetypes import guess_type
from os import environ
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.staticfiles import finders
from django.test import Client
from django.urls import reverse
from playwright.sync_api import Route, expect, sync_playwright

from apps.courts.models import Court
from apps.training.models import Coach, Training, TrainingEnrollment
from apps.users.models import Forehand, Player, SkillLevel
from tests.support.factories import make_player, make_user

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.skipif(
        not (environ.get("CHAT_BROWSER_EXECUTABLE") or environ.get("CHAT_E2E_URL")),
        reason="Браузер запускается на отдельном этапе CI",
    ),
]


@pytest.fixture
def coach_workspace_data() -> tuple[Coach, TrainingEnrollment, TrainingEnrollment]:
    """Готовит кабинет тренера с новой и обработанной заявками для браузерной проверки."""
    coach_user = make_user(email="browser-workspace-coach@test.local")
    coach = Coach.objects.create(
        user=coach_user,
        name="Сергей Наставник",
        slug="browser-workspace-coach",
        city="Москва",
        experience_years=12,
        specialization="Индивидуальная техника и подготовка к турнирам",
    )
    court = Court.objects.create(
        name="Корт Олимпийский",
        slug="browser-workspace-court",
        city="Москва",
        address="Олимпийский проспект, 16",
        surface="хард",
    )
    training = Training.objects.create(
        coach=coach,
        title="Вечерний интенсив по подаче",
        slug="browser-workspace-training",
        description="Разбор подачи и приёма",
        city="Москва",
        price_min=Decimal("4000.00"),
        duration_minutes=60,
        type_prices={"individual": 4000},
        skill_levels=["amateur"],
        schedule="Пн, Ср, Пт 19:00",
    )
    training.courts.add(court)

    player = make_player(
        email_suffix="browser-student",
        first_name="Марина",
        last_name="Волкова",
    )
    Player.objects.filter(pk=player.pk).update(
        city="Москва",
        skill_level=SkillLevel.AMATEUR,
        ntrp_level=Decimal("3.00"),
        forehand=Forehand.RIGHT,
        matches_played=8,
    )
    player.refresh_from_db()

    pending_enrollment = TrainingEnrollment.objects.create(
        training=training,
        assigned_coach=coach,
        assigned_at=datetime(2026, 12, 5, 9, 0, tzinfo=UTC),
        player=player,
        full_name="Марина Волкова",
        telegram="marina_tennis",
        whatsapp="8 (999) 777-66-55",
        email="marina@example.test",
        desired_court=court,
        preferred_datetime=datetime(2026, 12, 12, 16, 30, tzinfo=UTC),
        message="Хочу тренироваться два раза в неделю вечером.",
        status=TrainingEnrollment.Status.PENDING,
    )
    completed_enrollment = TrainingEnrollment.objects.create(
        training=training,
        assigned_coach=coach,
        assigned_at=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
        full_name="Олег Архивный",
        telegram="oleg_done",
        status=TrainingEnrollment.Status.COMPLETED,
    )
    return coach, pending_enrollment, completed_enrollment


def test_coach_workspace_responsive_layout_filtering_and_status_update(
    client: Client,
    coach_workspace_data: tuple[Coach, TrainingEnrollment, TrainingEnrollment],
) -> None:
    """Проверяет отсутствие горизонтального скролла (320/375/1280px), тач-таргеты, фильтры и XHR-статус."""
    coach, pending_enrollment, completed_enrollment = coach_workspace_data
    assert coach.user is not None
    client.force_login(coach.user)

    account_url = reverse("my_trainings")
    status_url = reverse(
        "enrollment_update_status", kwargs={"pk": pending_enrollment.pk}
    )
    account_response = client.get(account_url, secure=True)
    assert account_response.status_code == 200

    def serve(route: Route) -> None:
        """Обслуживает HTML, статику и XHR-обновление статуса без внешних сетевых запросов."""
        url = urlsplit(route.request.url)
        if url.netloc == "testserver" and url.path.startswith("/static/"):
            found = finders.find(url.path.removeprefix("/static/"))
            if isinstance(found, str):
                route.fulfill(
                    body=Path(found).read_bytes(),
                    content_type=guess_type(found)[0] or "application/octet-stream",
                )
            else:
                route.fulfill(status=404)
        elif url.netloc == "testserver" and url.path == account_url:
            route.fulfill(
                body=account_response.content,
                content_type="text/html; charset=utf-8",
            )
        elif (
            url.netloc == "testserver"
            and url.path == status_url
            and route.request.method == "POST"
        ):
            raw_body = route.request.post_data or ""
            parsed = parse_qs(raw_body)
            chosen_status = (parsed.get("status") or ["contacted"])[0]
            payload = {
                "ok": True,
                "status": chosen_status,
                "status_display": (
                    "Связались" if chosen_status == "contacted" else "Подтверждено"
                ),
                "filter_group": "active",
                "contacted_at_iso": "2026-12-07T14:25:00+03:00",
                "contacted_at_display": "07.12.2026 14:25",
            }
            route.fulfill(
                status=200,
                body=json.dumps(payload),
                content_type="application/json",
            )
        elif url.netloc == "testserver":
            route.fulfill(status=204)
        else:
            route.abort()

    with sync_playwright() as driver:
        browser = driver.chromium.launch(
            executable_path=environ.get("CHAT_BROWSER_EXECUTABLE"),
            headless=True,
        )
        context = browser.new_context(
            viewport={"width": 375, "height": 900},
            reduced_motion="reduce",
        )
        context.route("**/*", serve)
        context.add_cookies(
            [
                {
                    "name": "cookie_consent",
                    "value": "false",
                    "domain": "testserver",
                    "path": "/",
                }
            ]
        )
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        try:
            page.goto("https://testserver" + account_url)
            page.evaluate("document.fonts.ready")

            for width in (320, 375, 1280):
                page.set_viewport_size({"width": width, "height": 900})
                overflow = page.evaluate(
                    "document.documentElement.scrollWidth - window.innerWidth"
                )
                assert (
                    overflow <= 0
                ), f"Горизонтальный скролл на ширине {width}px: {overflow}"

            # Проверка десктопного поповера: не перекрывается нижней карточкой заявки
            page.set_viewport_size({"width": 1280, "height": 900})
            desktop_trigger = page.locator(
                f"#enrollment-{pending_enrollment.pk} .my-trainings-status-menu__trigger"
            )
            desktop_trigger.scroll_into_view_if_needed()
            desktop_trigger.click()
            desktop_popover = page.locator(
                f"#enrollment-{pending_enrollment.pk} .my-trainings-status-menu__popover"
            )
            expect(desktop_popover).to_be_visible()
            is_topmost_desktop = page.evaluate(
                """(enrollmentId) => {
                    const pop = document.querySelector(`#enrollment-${enrollmentId} .my-trainings-status-menu__popover`);
                    if (!pop) return false;
                    const rect = pop.getBoundingClientRect();
                    const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.bottom - 10);
                    return Boolean(hit && pop.contains(hit) && rect.left >= 0 && rect.right <= window.innerWidth);
                }""",
                pending_enrollment.pk,
            )
            assert (
                is_topmost_desktop
            ), "Десктопный список статуса перекрыт соседними карточками или вышел за экран"
            page.keyboard.press("Escape")
            expect(desktop_popover).to_be_hidden()

            # Проверка мобильной раскладки (375px): ровная сетка кнопок и bottom-sheet поверх всего
            page.set_viewport_size({"width": 375, "height": 812})
            btn_box = page.locator(
                f"#enrollment-{pending_enrollment.pk} .my-trainings__btn"
            ).first.bounding_box()
            assert btn_box is not None and btn_box["height"] >= 44

            pending_open_box = page.locator(
                f"#enrollment-{pending_enrollment.pk} .my-trainings-enrollment__primary-actions > a"
            ).first.bounding_box()
            completed_open_box = page.locator(
                f"#enrollment-{completed_enrollment.pk} .my-trainings-enrollment__primary-actions > a"
            ).first.bounding_box()
            assert pending_open_box is not None and completed_open_box is not None
            assert abs(pending_open_box["width"] - completed_open_box["width"]) <= 1
            assert abs(pending_open_box["x"] - completed_open_box["x"]) <= 1

            menu_trigger = page.locator(
                f"#enrollment-{pending_enrollment.pk} .my-trainings-status-menu__trigger"
            )
            menu_trigger.scroll_into_view_if_needed()
            menu_trigger.click()
            popover = page.locator(
                f"#enrollment-{pending_enrollment.pk} .my-trainings-status-menu__popover"
            )
            expect(popover).to_be_visible()
            mobile_sheet_diag = page.evaluate(
                """(enrollmentId) => {
                    const pop = document.querySelector(`#enrollment-${enrollmentId} .my-trainings-status-menu__popover`);
                    if (!pop) return { found: false };
                    const style = window.getComputedStyle(pop);
                    const rect = pop.getBoundingClientRect();
                    const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
                    return {
                        position: style.position,
                        left: rect.left,
                        right: rect.right,
                        bottom: rect.bottom,
                        innerWidth: window.innerWidth,
                        innerHeight: window.innerHeight,
                        hitInside: Boolean(hit && pop.contains(hit)),
                        hitTag: hit ? `${hit.tagName}.${hit.className}` : null,
                    };
                }""",
                pending_enrollment.pk,
            )
            assert (
                mobile_sheet_diag.get("position") == "fixed"
                and mobile_sheet_diag.get("left", -1) >= 6
                and mobile_sheet_diag.get("right", 9999)
                <= mobile_sheet_diag.get("innerWidth", 0) - 6
                and mobile_sheet_diag.get("bottom", 9999)
                <= mobile_sheet_diag.get("innerHeight", 0)
                and mobile_sheet_diag.get("hitInside") is True
            ), f"Мобильный bottom-sheet статуса смещён или перекрыт: {mobile_sheet_diag}"
            overflow_with_popover = page.evaluate(
                "document.documentElement.scrollWidth - window.innerWidth"
            )
            assert overflow_with_popover <= 0
            page.locator(
                f"#enrollment-{pending_enrollment.pk} .my-trainings-status-menu__close"
            ).click()
            expect(popover).to_be_hidden()

            pending_card = page.locator(f"#enrollment-{pending_enrollment.pk}")
            completed_card = page.locator(f"#enrollment-{completed_enrollment.pk}")

            page.locator('[data-enrollment-filter="pending"]').click()
            expect(pending_card).to_be_visible()
            expect(completed_card).to_be_hidden()

            page.locator('[data-enrollment-filter="active"]').click()
            expect(pending_card).to_be_hidden()
            expect(completed_card).to_be_hidden()
            expect(page.locator("[data-filter-empty]").first).to_be_visible()

            page.locator('[data-enrollment-filter="all"]').click()
            expect(pending_card).to_be_visible()
            expect(completed_card).to_be_visible()

            pending_card.get_by_role(
                "button", name="Отметить: связались", exact=True
            ).click()
            expect(pending_card.locator("[data-enrollment-status-badge]")).to_have_text(
                "Связались"
            )
            expect(pending_card.locator("[data-contacted-value]")).to_have_text(
                "07.12.2026 14:25"
            )
            expect(page.locator('[data-kpi-count="pending"]')).to_have_text("0")
            expect(page.locator('[data-kpi-count="active"]')).to_have_text("1")

            assert errors == []
        finally:
            context.close()
            browser.close()
