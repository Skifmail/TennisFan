"""Интеграционные тесты единого раздела «CRM-тренировки» и тарифов тренеров."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.core.sports import VenueSport
from apps.training.billing_services import get_coach_access_status
from apps.training.models import (
    Coach,
    CoachApplication,
    CoachApplicationStatus,
    CoachBillingSettings,
    CoachSubscription,
    CoachSubscriptionStatus,
    CoachTariffPlan,
    Training,
    TrainingCRMClient,
    TrainingCRMClientSource,
    TrainingCRMClientStatus,
    TrainingCRMContactActionType,
    TrainingCRMPaymentStatus,
    TrainingCRMSession,
    TrainingCRMSessionStatus,
    TrainingEnrollment,
)
from tests.support.factories import make_player, make_user


class TrainingCRMWorkspaceTests(TestCase):
    """Проверка единой CRM клиентов тренировок, занятий, дашборда и тарифов."""

    def setUp(self) -> None:
        self.admin = make_user(
            email="crm-admin@test.local",
            first_name="Олег",
            last_name="Админ",
            is_staff=True,
            is_superuser=True,
        )
        self.coach_user = make_user(
            email="crm-coach@test.local",
            first_name="Дмитрий",
            last_name="Тренер",
        )
        self.coach = Coach.objects.create(
            user=self.coach_user,
            name="Дмитрий Тренер",
            slug="dmitriy-trener",
            city="Москва",
            phone="+79991112233",
            is_active=True,
        )
        self.training = Training.objects.create(
            coach=self.coach,
            title="Индивидуальный теннис",
            slug="indiv-tennis",
            city="Москва",
            description="Тренировка на подачу",
            type_prices={"individual": 3500},
            is_active=True,
        )
        self.client.force_login(self.admin)

    def test_sidebar_and_hub_unify_training_sections_under_crm_title(self) -> None:
        """Раздел в админке называется «CRM-тренировки» и рендерит сводный дашборд."""
        hub_url = reverse("admin:app_list", kwargs={"app_label": "training"})
        response = self.client.get(hub_url, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "CRM-тренировки")
        self.assertContains(response, "Сводка CRM")
        self.assertContains(response, "База клиентов")
        self.assertContains(response, "Журнал занятий")
        self.assertContains(response, "Заявки с сайта")
        self.assertContains(response, "Бесплатный режим")

    def test_manual_off_platform_client_and_quick_session_and_contact_workflow(
        self,
    ) -> None:
        """Админ вручную вносит клиента с Авито, добавляет занятие и звонок в 1 клик."""
        add_url = reverse("admin:training_trainingcrmclient_add")
        response = self.client.post(
            add_url,
            {
                "full_name": "Сергей Смирнов",
                "source": TrainingCRMClientSource.AVITO,
                "source_details": "Объявление спарринг Лужники",
                "status": TrainingCRMClientStatus.LEAD,
                "assigned_coach": str(self.coach.pk),
                "phone": "8 (916) 555-44-33",
                "telegram": "@sergey_tennis",
                "sports": ["tennis"],
                "city": "Москва",
                "preferred_location_note": "Лужники, будни 20:00",
                "notes": "Раньше играл 2 года, хочет поставить бэкхенд",
            },
            secure=True,
        )
        self.assertEqual(response.status_code, 302)
        crm_client = TrainingCRMClient.objects.get(full_name="Сергей Смирнов")
        self.assertEqual(crm_client.source, TrainingCRMClientSource.AVITO)
        self.assertEqual(crm_client.sport, VenueSport.TENNIS)
        self.assertEqual(crm_client.phone_url, "tel:+79165554433")

        # Поиск по кириллице в любом регистре и по номеру телефона
        changelist_url = reverse("admin:training_trainingcrmclient_changelist")
        for query in ("сергей", "СМИРНОВ", "9165554433", "sergey_tennis"):
            search_resp = self.client.get(changelist_url, {"q": query}, secure=True)
            self.assertContains(search_resp, "Сергей Смирнов")

        # Быстрое добавление тренировки из карточки клиента
        scheduled_dt = timezone.localtime(timezone.now() + timedelta(days=1)).strftime(
            "%Y-%m-%dT19:00"
        )
        sess_resp = self.client.post(
            reverse(
                "admin:training_trainingcrmclient_quick_session",
                args=[crm_client.pk],
            ),
            {
                "scheduled_at": scheduled_dt,
                "training_type": "individual",
                "coach_id": str(self.coach.pk),
                "price": "4000",
                "payment_status": TrainingCRMPaymentStatus.PAID,
                "status": TrainingCRMSessionStatus.COMPLETED,
                "location_text": "Корт Лужники №3",
                "duration_minutes": "90",
                "notes": "Отработали подачу и приём",
            },
            secure=True,
        )
        self.assertEqual(sess_resp.status_code, 302)
        crm_client.refresh_from_db()
        self.assertEqual(crm_client.status, TrainingCRMClientStatus.ACTIVE)
        session = TrainingCRMSession.objects.get(client=crm_client)
        self.assertEqual(session.price, Decimal("4000.00"))
        self.assertEqual(session.duration_minutes, 90)

        # Быстрая фиксация звонка и даты следующего контакта
        next_date = (timezone.localdate() + timedelta(days=3)).isoformat()
        contact_resp = self.client.post(
            reverse(
                "admin:training_trainingcrmclient_quick_contact",
                args=[crm_client.pk],
            ),
            {
                "action_type": TrainingCRMContactActionType.CALL,
                "status_after": TrainingCRMClientStatus.ACTIVE,
                "next_contact_date": next_date,
                "note": "Договорились играть каждый четверг",
            },
            secure=True,
        )
        self.assertEqual(contact_resp.status_code, 302)
        crm_client.refresh_from_db()
        self.assertIsNotNone(crm_client.last_contacted_at)
        self.assertEqual(crm_client.next_contact_date.isoformat(), next_date)

        # Карточка клиента отображает и тренировку, и историю контактов
        card_resp = self.client.get(
            reverse("admin:training_trainingcrmclient_change", args=[crm_client.pk]),
            secure=True,
        )
        self.assertEqual(card_resp.status_code, 200)
        self.assertContains(card_resp, "Корт Лужники №3")
        self.assertContains(card_resp, "Договорились играть каждый четверг")

    def test_site_enrollment_automatically_syncs_into_unified_crm_database(
        self,
    ) -> None:
        """Заявка с сайта автоматически попадает в единую базу клиентов без дублей."""
        player = make_player(email_suffix="crm-sync-player")
        self.client.force_login(player.user)
        response = self.client.post(
            reverse("training_enroll", args=[self.training.slug]),
            {
                "full_name": "Марина Клиент",
                "contact_method": "telegram",
                "contact_value": "@marina_play",
                "message": "Хочу записаться на выходных",
                "agree_legal": "on",
            },
            secure=True,
        )
        self.assertEqual(response.status_code, 302)

        enrollment = TrainingEnrollment.objects.get(full_name="Марина Клиент")
        self.assertIsNotNone(enrollment.crm_client_id)
        assert enrollment.crm_client is not None
        self.assertEqual(enrollment.crm_client.source, TrainingCRMClientSource.SITE)
        self.assertEqual(enrollment.crm_client.player_id, player.pk)
        self.assertEqual(enrollment.crm_client.telegram, "@marina_play")

    def test_player_defaults_endpoint_returns_profile_contacts(self) -> None:
        """JSON-эндпоинт автозаполнения возвращает контакты зарегистрированного игрока."""
        player = make_player(email_suffix="defaults-check")
        player.city = "Казань"
        player.telegram = "@kazan_player"
        player.save(update_fields=["city", "telegram"])

        resp = self.client.get(
            reverse(
                "admin:training_trainingcrmclient_player_defaults",
                args=[player.pk],
            ),
            secure=True,
        )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual(payload["city"], "Казань")
        self.assertEqual(payload["telegram"], "@kazan_player")

    def test_one_click_coach_application_decision_from_crm(self) -> None:
        """Заявка на тренера одобряется из карточки в 1 клик с переходом к тренеру."""
        app = CoachApplication.objects.create(
            applicant_name="Павел Кандидат",
            applicant_email="pavel-coach@test.local",
            name="Павел Кандидат",
            city="Санкт-Петербург",
            experience_years=7,
        )
        resp = self.client.post(
            reverse("admin:training_coachapplication_decide", args=[app.pk]),
            {"decision": "approve"},
            secure=True,
        )
        self.assertEqual(resp.status_code, 302)
        app.refresh_from_db()
        self.assertEqual(app.status, CoachApplicationStatus.APPROVED)
        self.assertIsNotNone(app.coach)


class CoachBillingAndTariffToggleTests(TestCase):
    """По умолчанию всё бесплатно; при включении тарифов действуют квоты и подписки."""

    def setUp(self) -> None:
        self.admin = make_user(
            email="billing-admin@test.local", is_staff=True, is_superuser=True
        )
        self.coach_user = make_user(email="billing-coach@test.local")
        self.coach = Coach.objects.create(
            user=self.coach_user,
            name="Тренер Тарифов",
            slug="trener-tarifov",
            city="Москва",
            is_active=False,
        )

    def _training_payload(
        self, title: str, *, is_active: bool = True
    ) -> dict[str, object]:
        data: dict[str, object] = {
            "title": title,
            "description": "Описание программы",
            "sports": ["tennis"],
            "skill_levels": ["novice"],
            "type_prices_checked_individual": "on",
            "type_prices_price_individual": "2500",
            "city": "Москва",
            "duration_minutes": "60",
            "max_participants": "1",
        }
        if is_active:
            data["is_active"] = "on"
        return data

    def test_free_mode_by_default_allows_unlimited_trainings_and_profile_activation(
        self,
    ) -> None:
        """При выключенных тарифах тренер бесплатно активирует профиль и публикует тренировки."""
        settings = CoachBillingSettings.load()
        self.assertFalse(settings.tariffs_enabled)

        self.client.force_login(self.coach_user)
        act_resp = self.client.post(reverse("coach_profile_activate"), secure=True)
        self.assertEqual(act_resp.status_code, 302)
        self.coach.refresh_from_db()
        self.assertTrue(self.coach.is_active)

        create_resp = self.client.post(
            reverse("training_add"),
            self._training_payload("Свободная тренировка"),
            secure=True,
        )
        self.assertEqual(create_resp.status_code, 302)
        created = Training.objects.get(title="Свободная тренировка")
        self.assertTrue(created.is_active)

    def test_enabling_tariffs_enforces_limits_and_respects_subscriptions_and_grants(
        self,
    ) -> None:
        """После включения тарифов публикации ограничиваются квотой плана или льготой."""
        settings = CoachBillingSettings.load()
        settings.tariffs_enabled = True
        settings.coach_cabinet_requires_tariff = True
        settings.training_publish_requires_tariff = True
        settings.free_active_trainings_limit = 0
        settings.save()

        self.client.force_login(self.coach_user)

        # Без подписки профиль не активируется, а новая тренировка сохраняется скрытой
        self.client.post(reverse("coach_profile_activate"), secure=True)
        self.coach.refresh_from_db()
        self.assertFalse(self.coach.is_active)

        self.client.post(
            reverse("training_add"),
            self._training_payload("Тренировка без тарифа"),
            secure=True,
        )
        hidden_training = Training.objects.get(title="Тренировка без тарифа")
        self.assertFalse(hidden_training.is_active)

        # Подключаем тариф с лимитом 1 активная тренировка
        plan, _ = CoachTariffPlan.objects.update_or_create(
            slug="test-single",
            defaults={
                "name": "Старт 1",
                "price_monthly": Decimal("990.00"),
                "duration_days": 30,
                "max_active_trainings": 1,
                "allows_profile_publication": True,
                "is_active": True,
            },
        )
        sub = CoachSubscription.objects.create(
            coach=self.coach,
            plan=plan,
            status=CoachSubscriptionStatus.ACTIVE,
            price_paid=Decimal("990.00"),
        )

        # Теперь профиль активируется и 1-я тренировка публикуется
        self.client.post(reverse("coach_profile_activate"), secure=True)
        self.coach.refresh_from_db()
        self.assertTrue(self.coach.is_active)

        self.client.post(
            reverse("training_add"),
            self._training_payload("Первая по тарифу"),
            secure=True,
        )
        first = Training.objects.get(title="Первая по тарифу")
        self.assertTrue(first.is_active)

        # 2-я сверх лимита сохраняется скрытой
        self.client.post(
            reverse("training_add"),
            self._training_payload("Вторая сверх лимита"),
            secure=True,
        )
        second = Training.objects.get(title="Вторая сверх лимита")
        self.assertFalse(second.is_active)

        # Админ выдаёт бесплатную безлимитную льготу — ограничение снимается
        sub.is_free_grant = True
        sub.save(update_fields=["is_free_grant"])
        access = get_coach_access_status(self.coach)
        self.assertTrue(access.can_publish_training)
        self.assertTrue(access.is_unlimited_trainings)

    def test_billing_settings_singleton_redirects_changelist_to_edit_form(self) -> None:
        """Пункт меню «Настройки тарифов» сразу открывает форму singleton-настроек."""
        self.client.force_login(self.admin)
        resp = self.client.get(
            reverse("admin:training_coachbillingsettings_changelist"),
            secure=True,
        )
        self.assertEqual(resp.status_code, 302)
        change_resp = self.client.get(resp["Location"], secure=True)
        self.assertEqual(change_resp.status_code, 200)
        self.assertContains(change_resp, "Управление монетизацией и тарифами тренеров")
