"""Тесты обновлённого рабочего кабинета тренера на странице «Мои тренировки»."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal
from importlib import import_module
from pathlib import Path

from django.apps import apps
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from apps.courts.models import Court
from apps.training.models import Coach, Training, TrainingEnrollment
from apps.users.models import Forehand, Player, SkillLevel
from tests.support.factories import make_player, make_user


class MyTrainingsCoachWorkspaceTests(TestCase):
    """Проверка дат заявки/связи, сводки тренера, карточек клиентов и смены статуса."""

    def setUp(self) -> None:
        self.coach_user = make_user(email="workspace-coach@test.local")
        self.coach = Coach.objects.create(
            user=self.coach_user,
            name="Алексей Тренер",
            slug="workspace-coach",
            city="Москва",
            experience_years=9,
            specialization="Постановка подачи и тактика одиночной игры",
            phone="+7 (999) 555-11-22",
            telegram="@coach_alex",
        )
        self.other_coach = Coach.objects.create(
            name="Мария Тренер",
            slug="workspace-other-coach",
            city="Химки",
        )
        self.court = Court.objects.create(
            name="Лужники Мультиспорт",
            slug="workspace-court-luzhniki",
            city="Москва",
            address="ул. Лужнецкая наб., 24",
            surface="хард",
        )
        self.training = Training.objects.create(
            title="Индивидуальный разбор техники",
            slug="workspace-individual-tech",
            description="Интенсивная тренировка с видеоразбором",
            city="Москва",
            coach=self.coach,
            price_min=Decimal("3500.00"),
            price_max=Decimal("4500.00"),
            court_has_extra_fee=True,
            duration_minutes=90,
            max_participants=2,
            type_prices={"individual": 3500, "split": 4500},
            skill_levels=["amateur", "experienced"],
            schedule="Вт, Чт 19:00–22:00",
        )
        self.training.courts.add(self.court)

        self.draft_training = Training.objects.create(
            title="Закрытая сплит-группа",
            slug="workspace-draft-group",
            description="Черновик программы",
            city="Москва",
            coach=self.coach,
            is_active=False,
        )
        self.other_training = Training.objects.create(
            title="Утренняя группа выходного дня",
            slug="workspace-other-training",
            description="Групповая программа другого тренера",
            city="Химки",
            coach=self.other_coach,
        )

        self.player = make_player(
            email_suffix="workspace-student",
            first_name="Дмитрий",
            last_name="Смирнов",
        )
        Player.objects.filter(pk=self.player.pk).update(
            city="Москва",
            skill_level=SkillLevel.AMATEUR,
            ntrp_level=Decimal("3.50"),
            forehand=Forehand.RIGHT,
            matches_played=14,
        )
        self.player.refresh_from_db()

        self.client.force_login(self.coach_user)

    def test_save_manages_contacted_at_lifecycle(self) -> None:
        """Поле contacted_at заполняется при связи и очищается при возврате в ожидание."""
        enrollment = TrainingEnrollment.objects.create(
            training=self.training,
            assigned_coach=self.coach,
            assigned_at=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
            full_name="Клиент Тест",
        )
        self.assertIsNone(enrollment.contacted_at)

        enrollment.status = TrainingEnrollment.Status.CONTACTED
        enrollment.save(update_fields=["status", "updated_at"])
        enrollment.refresh_from_db()
        self.assertIsNotNone(enrollment.contacted_at)
        first_contacted_at = enrollment.contacted_at

        enrollment.status = TrainingEnrollment.Status.CONFIRMED
        enrollment.save(update_fields=["status", "updated_at"])
        enrollment.refresh_from_db()
        self.assertEqual(enrollment.contacted_at, first_contacted_at)

        enrollment.status = TrainingEnrollment.Status.PENDING
        enrollment.save(update_fields=["status", "updated_at"])
        enrollment.refresh_from_db()
        self.assertIsNone(enrollment.contacted_at)

        cancelled = TrainingEnrollment.objects.create(
            training=self.training,
            assigned_coach=self.coach,
            assigned_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
            full_name="Отменённый Клиент",
            status=TrainingEnrollment.Status.CANCELLED,
        )
        self.assertIsNone(cancelled.contacted_at)

    def test_migration_0027_backfills_contacted_statuses_only(self) -> None:
        """Миграция 0027 переносит updated_at в contacted_at только для обработанных заявок."""
        migration_module = import_module(
            "apps.training.migrations.0027_trainingenrollment_contacted_at"
        )
        stamp = datetime(2026, 11, 15, 13, 45, tzinfo=UTC)

        contacted = TrainingEnrollment.objects.create(
            training=self.training,
            status=TrainingEnrollment.Status.CONTACTED,
            full_name="Уже связались",
        )
        pending = TrainingEnrollment.objects.create(
            training=self.training,
            status=TrainingEnrollment.Status.PENDING,
            full_name="Ещё ждёт",
        )
        cancelled = TrainingEnrollment.objects.create(
            training=self.training,
            status=TrainingEnrollment.Status.CANCELLED,
            full_name="Отменили",
        )
        TrainingEnrollment.objects.filter(
            pk__in=[contacted.pk, pending.pk, cancelled.pk]
        ).update(contacted_at=None, updated_at=stamp)

        schema_editor = connection.schema_editor()
        migration_module.backfill_contacted_at(apps, schema_editor)

        contacted.refresh_from_db()
        pending.refresh_from_db()
        cancelled.refresh_from_db()
        self.assertEqual(contacted.contacted_at, stamp)
        self.assertIsNone(pending.contacted_at)
        self.assertIsNone(cancelled.contacted_at)

    def test_workspace_renders_dates_player_badges_kpis_and_pending_first_order(
        self,
    ) -> None:
        """Кабинет тренера выводит даты заявки/связи, инфо об игроке, KPI и приоритет новых заявок."""
        older_completed = TrainingEnrollment.objects.create(
            training=self.training,
            assigned_coach=self.coach,
            assigned_at=datetime(2026, 12, 1, 8, 0, tzinfo=UTC),
            full_name="Завершённый Ученик",
            status=TrainingEnrollment.Status.COMPLETED,
        )
        contacted_student = TrainingEnrollment.objects.create(
            training=self.training,
            assigned_coach=self.coach,
            assigned_at=datetime(2026, 12, 2, 8, 0, tzinfo=UTC),
            player=self.player,
            full_name="Дмитрий Смирнов",
            telegram="dmitry_tennis",
            whatsapp="8 (916) 222-33-44",
            email="dmitry@test.local",
            desired_court=self.court,
            preferred_datetime=datetime(2026, 12, 10, 16, 0, tzinfo=UTC),
            message="Хочу подтянуть вторую подачу и приём.",
            status=TrainingEnrollment.Status.CONTACTED,
        )
        pending_guest = TrainingEnrollment.objects.create(
            training=self.training,
            assigned_coach=self.coach,
            assigned_at=datetime(2026, 12, 3, 8, 0, tzinfo=UTC),
            full_name="Елена Новая",
            whatsapp="+7 903 111-22-33",
            status=TrainingEnrollment.Status.PENDING,
        )
        delegated = TrainingEnrollment.objects.create(
            training=self.other_training,
            assigned_coach=self.coach,
            assigned_at=datetime(2026, 12, 4, 9, 0, tzinfo=UTC),
            full_name="Игорь Переданный",
            status=TrainingEnrollment.Status.CANCELLED,
        )

        TrainingEnrollment.objects.filter(pk=older_completed.pk).update(
            created_at=datetime(2026, 12, 5, 10, 0, tzinfo=UTC),
            contacted_at=datetime(2026, 12, 5, 11, 30, tzinfo=UTC),
        )
        TrainingEnrollment.objects.filter(pk=contacted_student.pk).update(
            created_at=datetime(2026, 12, 4, 7, 20, tzinfo=UTC),
            contacted_at=datetime(2026, 12, 4, 9, 45, tzinfo=UTC),
        )
        TrainingEnrollment.objects.filter(pk=pending_guest.pk).update(
            created_at=datetime(2026, 12, 2, 6, 10, tzinfo=UTC),
            contacted_at=None,
        )
        TrainingEnrollment.objects.filter(pk=delegated.pk).update(
            created_at=datetime(2026, 12, 3, 12, 0, tzinfo=UTC),
            contacted_at=None,
        )

        response = self.client.get(reverse("my_trainings"), secure=True)
        self.assertEqual(response.status_code, 200)

        stats = response.context["coach_stats"]
        self.assertEqual(stats["trainings_total"], 2)
        self.assertEqual(stats["trainings_active"], 1)
        self.assertEqual(stats["enrollments_total"], 4)
        self.assertEqual(stats["pending_count"], 1)
        self.assertEqual(stats["active_count"], 1)
        self.assertEqual(stats["archive_count"], 2)
        self.assertEqual(stats["delegated_count"], 1)

        html = response.content.decode("utf-8")
        for expected in (
            "Рабочее место тренера",
            "Дата заявки",
            "Дата связи",
            "02.12.2026 09:10",
            "04.12.2026 10:20",
            "04.12.2026 12:45",
            "Ожидает ответа",
            "Отменена без связи",
            "Любитель · NTRP 3.5",
            "Правша",
            "Матчей: 14",
            "Профиль игрока",
            "Гость без аккаунта",
            "Лужники Мультиспорт",
            "Хочу подтянуть вторую подачу и приём.",
            "@dmitry_tennis",
            'href="tel:+79162223344"',
            "Позвонить",
            "Опубликована",
            "Снята с публикации",
            "Вт, Чт 19:00–22:00",
            "Из них передано вам: 1",
            "Исходный тренер: Мария Тренер",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, html)

        pos_pending = html.index(f'id="enrollment-{pending_guest.pk}"')
        pos_contacted = html.index(f'id="enrollment-{contacted_student.pk}"')
        pos_completed = html.index(f'id="enrollment-{older_completed.pk}"')
        self.assertLess(pos_pending, pos_contacted)
        self.assertLess(pos_contacted, pos_completed)

    def test_enrollment_contact_records_contacted_at_and_redirects(self) -> None:
        """Переход в мессенджер из кабинета фиксирует статус «Связались» и дату связи."""
        enrollment = TrainingEnrollment.objects.create(
            training=self.training,
            assigned_coach=self.coach,
            assigned_at=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
            full_name="Анна Мессенджер",
            telegram="@anna_play",
        )
        url = reverse(
            "enrollment_contact",
            kwargs={"pk": enrollment.pk, "method": "telegram"},
        )
        response = self.client.get(url, secure=True)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "https://t.me/anna_play")
        enrollment.refresh_from_db()
        self.assertEqual(enrollment.status, TrainingEnrollment.Status.CONTACTED)
        self.assertIsNotNone(enrollment.contacted_at)

    def test_enrollment_update_status_supports_html_and_xhr_and_enforces_access(
        self,
    ) -> None:
        """Ручное обновление статуса работает через форму и fetch и защищено проверкой прав."""
        enrollment = TrainingEnrollment.objects.create(
            training=self.training,
            assigned_coach=self.coach,
            assigned_at=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
            full_name="Сергей Статус",
        )
        status_url = reverse("enrollment_update_status", kwargs={"pk": enrollment.pk})

        xhr_resp = self.client.post(
            status_url,
            {"status": TrainingEnrollment.Status.CONTACTED},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            secure=True,
        )
        self.assertEqual(xhr_resp.status_code, 200)
        payload = xhr_resp.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "contacted")
        self.assertEqual(payload["status_display"], "Связались")
        self.assertEqual(payload["filter_group"], "active")
        self.assertTrue(payload["contacted_at_display"])

        enrollment.refresh_from_db()
        self.assertIsNotNone(enrollment.contacted_at)

        html_resp = self.client.post(
            status_url,
            {"status": TrainingEnrollment.Status.CONFIRMED},
            secure=True,
        )
        self.assertEqual(html_resp.status_code, 302)
        self.assertEqual(
            html_resp["Location"],
            f"{reverse('my_trainings')}#enrollment-{enrollment.pk}",
        )
        enrollment.refresh_from_db()
        self.assertEqual(enrollment.status, TrainingEnrollment.Status.CONFIRMED)

        bad_resp = self.client.post(
            status_url,
            {"status": "unknown_state"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            secure=True,
        )
        self.assertEqual(bad_resp.status_code, 400)

        stranger_user = make_user(email="stranger-coach@test.local")
        Coach.objects.create(
            user=stranger_user,
            name="Чужой Тренер",
            slug="stranger-coach",
            city="Москва",
        )
        self.client.force_login(stranger_user)
        forbidden = self.client.post(
            status_url,
            {"status": TrainingEnrollment.Status.COMPLETED},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            secure=True,
        )
        self.assertEqual(forbidden.status_code, 403)
        enrollment.refresh_from_db()
        self.assertEqual(enrollment.status, TrainingEnrollment.Status.CONFIRMED)

    def test_my_trainings_styles_use_only_brand_css_variables(self) -> None:
        """Стили .my-trainings используют только фирменные CSS-переменные без сторонних hex-цветов."""
        css_path = (
            Path(__file__).resolve().parents[2]
            / "static"
            / "css"
            / "pages"
            / "training.css"
        )
        css = css_path.read_text(encoding="utf-8")
        marker = "/* --------------------------------------------------------------------------\n   Мои тренировки:"
        self.assertIn(marker, css)
        my_trainings_css = css.split(marker, 1)[1]
        hex_matches = re.findall(r"#[0-9a-fA-F]{3,8}\b", my_trainings_css)
        self.assertEqual(hex_matches, [])
