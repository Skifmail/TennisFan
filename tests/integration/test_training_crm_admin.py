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

    def test_client_changelist_renders_compact_cards_and_keeps_sidebar_working(
        self,
    ) -> None:
        """Список клиентов рендерится компактными карточками и не ломает сайдбар админки."""
        TrainingCRMClient.objects.create(
            full_name="Маргарита Егупова",
            source=TrainingCRMClientSource.SITE,
            source_details="Тренировки по теннису в Раменском",
            status=TrainingCRMClientStatus.LEAD,
            assigned_coach=self.coach,
            phone="+79168100226",
            city="Раменское, Жуковский, Люберцы",
            skill_level="Новичок (1.5–2.4)",
        )
        url = reverse("admin:training_trainingcrmclient_changelist")
        response = self.client.get(url, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "tcrm-client-name")
        self.assertContains(response, "Сайт TennisFan")
        self.assertContains(response, "Сводка CRM")

    def test_client_with_unparsed_phone_still_shows_number_in_changelist(
        self,
    ) -> None:
        """Номер с лишней цифрой виден в списке, а не пропадает молча."""
        TrainingCRMClient.objects.create(
            full_name="Аделя",
            phone="+792725290658",
            source=TrainingCRMClientSource.OTHER,
            source_details="Воскресенск корты",
            status=TrainingCRMClientStatus.LEAD,
        )
        url = reverse("admin:training_trainingcrmclient_changelist")
        response = self.client.get(url, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "+792725290658")
        self.assertContains(response, "tcrm-chip--invalid")
        self.assertNotContains(response, "tel:+792725290658")

    def test_client_phone_is_formatted_and_clickable_in_changelist(self) -> None:
        """Корректный номер показан читаемо и со ссылкой tel:."""
        TrainingCRMClient.objects.create(
            full_name="Юлия Соколова",
            phone="8 (916) 389-08-86",
            source=TrainingCRMClientSource.SITE,
            status=TrainingCRMClientStatus.LEAD,
        )
        url = reverse("admin:training_trainingcrmclient_changelist")
        response = self.client.get(url, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "+7 (916) 389-08-86")
        self.assertContains(response, "tel:+79163890886")

    def test_admin_rejects_phone_with_extra_digits(self) -> None:
        """Номер с лишними цифрами не сохраняется — форма показывает ошибку."""
        response = self.client.post(
            reverse("admin:training_trainingcrmclient_add"),
            {
                "full_name": "Аделя",
                "source": TrainingCRMClientSource.OTHER,
                "status": TrainingCRMClientStatus.LEAD,
                "phone": "+792725290658",
                "sports": ["tennis"],
            },
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "10 цифр без кода страны")
        self.assertFalse(TrainingCRMClient.objects.filter(full_name="Аделя").exists())

    def test_admin_normalizes_valid_phone_on_save(self) -> None:
        """Корректный номер сохраняется в едином формате +7XXXXXXXXXX."""
        response = self.client.post(
            reverse("admin:training_trainingcrmclient_add"),
            {
                "full_name": "Юлия Соколова",
                "source": TrainingCRMClientSource.SITE,
                "status": TrainingCRMClientStatus.LEAD,
                "phone": "+7 (916) 389-08-86",
                "sports": ["tennis"],
            },
            secure=True,
        )

        self.assertEqual(response.status_code, 302)
        crm_client = TrainingCRMClient.objects.get(full_name="Юлия Соколова")
        self.assertEqual(crm_client.phone, "+79163890886")
        self.assertEqual(crm_client.phone_url, "tel:+79163890886")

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

    def test_all_crm_admin_changelists_add_and_change_views_render_without_error(
        self,
    ) -> None:
        """Все списки, формы создания и карточки раздела «CRM-тренировки» отвечают 200 (Django 6 format_html)."""
        self.client.force_login(self.admin)
        now = timezone.now()

        second_coach = Coach.objects.create(
            name="Мария Льгота",
            slug="maria-free-sub",
            city="Москва",
            phone="+79990001122",
            is_active=True,
        )
        Coach.objects.create(
            name="Павел Безподписки",
            slug="pavel-no-sub",
            city="Москва",
            phone="+79990003344",
            is_active=True,
        )
        training = Training.objects.create(
            coach=self.coach,
            title="Программа рендера CRM",
            slug="crm-render-program",
            city="Москва",
            description="Проверка всех представлений админки",
            type_prices={"individual": 3500},
            is_active=True,
        )
        limited_plan = CoachTariffPlan.objects.create(
            name="Профи 5",
            slug="pro-5-check",
            price_monthly=Decimal("1900.00"),
            duration_days=30,
            max_active_trainings=5,
            is_active=True,
        )
        unlimited_plan = CoachTariffPlan.objects.create(
            name="Безлимит",
            slug="unlim-check",
            price_monthly=Decimal("3900.00"),
            duration_days=30,
            max_active_trainings=0,
            is_active=True,
        )
        active_sub = CoachSubscription.objects.create(
            coach=self.coach,
            plan=limited_plan,
            status=CoachSubscriptionStatus.ACTIVE,
            is_free_grant=False,
            price_paid=Decimal("1900.00"),
            started_at=now - timedelta(days=2),
            expires_at=now + timedelta(days=28),
        )
        expired_sub = CoachSubscription.objects.create(
            coach=second_coach,
            plan=unlimited_plan,
            status=CoachSubscriptionStatus.EXPIRED,
            is_free_grant=False,
            started_at=now - timedelta(days=40),
            expires_at=now - timedelta(days=10),
        )
        free_sub = CoachSubscription.objects.create(
            coach=second_coach,
            plan=None,
            status=CoachSubscriptionStatus.ACTIVE,
            is_free_grant=True,
            started_at=now - timedelta(days=1),
            expires_at=now + timedelta(days=10),
        )

        player = make_player(email_suffix="crm_render")
        crm_client_linked = TrainingCRMClient.objects.create(
            full_name="Клиент Сайта",
            player=player,
            source=TrainingCRMClientSource.SITE,
            status=TrainingCRMClientStatus.TRIAL,
            assigned_coach=self.coach,
            phone="+79995554433",
            telegram="@render_client",
            whatsapp="+79995554433",
            next_contact_date=timezone.localdate(),
        )
        crm_client_plain = TrainingCRMClient.objects.create(
            full_name="Клиент Без Контактов",
            source=TrainingCRMClientSource.AVITO,
            status=TrainingCRMClientStatus.LEAD,
        )
        session_unpaid = TrainingCRMSession.objects.create(
            client=crm_client_linked,
            coach=self.coach,
            training=training,
            scheduled_at=now + timedelta(hours=3),
            price=Decimal("3500.00"),
            court_price=Decimal("1500.00"),
            payment_status=TrainingCRMPaymentStatus.UNPAID,
            status=TrainingCRMSessionStatus.SCHEDULED,
            location_text="Лужники, корт 2",
        )
        TrainingCRMSession.objects.create(
            client=crm_client_plain,
            scheduled_at=now - timedelta(days=1),
            price=Decimal("2500.00"),
            payment_status=TrainingCRMPaymentStatus.PAID,
            status=TrainingCRMSessionStatus.COMPLETED,
        )
        enrollment = TrainingEnrollment.objects.create(
            training=training,
            requested_coach=self.coach,
            crm_client=crm_client_linked,
            full_name="Клиент Сайта",
            telegram="@render_client",
        )
        app_pending = CoachApplication.objects.create(
            applicant_name="Кандидат Тренер",
            city="Москва",
            phone="+79998887766",
            status=CoachApplicationStatus.PENDING,
        )
        CoachApplication.objects.create(
            applicant_name="Одобренный Тренер",
            city="Москва",
            phone="+79998887755",
            status=CoachApplicationStatus.APPROVED,
            coach=self.coach,
        )

        settings = CoachBillingSettings.load()
        for tariffs_enabled in (False, True):
            settings.tariffs_enabled = tariffs_enabled
            settings.save(update_fields=["tariffs_enabled"])

            changelist_models = (
                "trainingcrmclient",
                "trainingcrmsession",
                "trainingenrollment",
                "coach",
                "coachapplication",
                "training",
                "coachtariffplan",
                "coachsubscription",
            )
            for model_name in changelist_models:
                cl_url = reverse(f"admin:training_{model_name}_changelist")
                cl_resp = self.client.get(cl_url, secure=True)
                self.assertEqual(
                    cl_resp.status_code,
                    200,
                    f"Changelist {model_name} failed (tariffs={tariffs_enabled})",
                )

        CoachSubscription.objects.filter(pk=free_sub.pk).delete()
        coach_cl = self.client.get(
            reverse("admin:training_coach_changelist"),
            secure=True,
        )
        self.assertEqual(coach_cl.status_code, 200)
        self.assertContains(coach_cl, "Без тарифа")

        add_models = (
            "trainingcrmclient",
            "trainingcrmsession",
            "trainingenrollment",
            "coach",
            "coachapplication",
            "training",
            "coachtariffplan",
            "coachsubscription",
        )
        for model_name in add_models:
            add_url = reverse(f"admin:training_{model_name}_add")
            add_resp = self.client.get(add_url, secure=True)
            self.assertEqual(add_resp.status_code, 200, f"Add view {model_name} failed")

        change_targets = (
            ("trainingcrmclient", crm_client_linked.pk),
            ("trainingcrmsession", session_unpaid.pk),
            ("trainingenrollment", enrollment.pk),
            ("coach", self.coach.pk),
            ("coach", second_coach.pk),
            ("coachapplication", app_pending.pk),
            ("training", training.pk),
            ("coachtariffplan", limited_plan.pk),
            ("coachsubscription", active_sub.pk),
            ("coachsubscription", expired_sub.pk),
            ("coachbillingsettings", settings.pk),
        )
        for model_name, obj_id in change_targets:
            ch_url = reverse(f"admin:training_{model_name}_change", args=[obj_id])
            ch_resp = self.client.get(ch_url, secure=True)
            self.assertEqual(
                ch_resp.status_code,
                200,
                f"Change view {model_name}#{obj_id} failed",
            )
