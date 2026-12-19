"""Интеграционные тесты синхронизации, команд, админки и витрины онлайн-расписания кортов."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import MagicMock, patch

from django.conf import settings as django_settings
from django.contrib import admin
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.courts.admin import CourtAdmin, CourtScheduleSourceInline
from apps.courts.models import (
    Court,
    CourtAvailabilitySlot,
    CourtDiscoveryCandidate,
    CourtDiscoveryRun,
    CourtScheduleProvider,
    CourtScheduleSource,
)
from apps.courts.schedule.sync import sync_source
from apps.courts.schedule.types import DetectedScheduleSource, ProviderError, SlotData
from apps.courts.surfaces import CourtSurface
from apps.users.models import User


def _make_court(
    *,
    name: str,
    slug: str,
    city: str = "Москва",
    website: str = "",
    is_indoor: bool = True,
    is_outdoor: bool = False,
    indoor_surfaces: list[str] | None = None,
) -> Court:
    """Создать активный тестовый корт."""
    return Court.objects.create(
        name=name,
        slug=slug,
        city=city,
        address="ул. Спортивная, 1",
        indoor_surfaces=(
            indoor_surfaces if indoor_surfaces is not None else [CourtSurface.HARD]
        ),
        is_indoor=is_indoor,
        is_outdoor=is_outdoor,
        website=website,
        is_active=True,
    )


class CourtScheduleSyncTestCase(TestCase):
    """Тесты сервиса синхронизации и management-команд."""

    def setUp(self) -> None:
        self.court = _make_court(
            name="Теннис Марфино",
            slug="tennis-marfino",
            website="https://tennis-marfino.ru/",
        )
        self.source = CourtScheduleSource.objects.create(
            court=self.court,
            provider=CourtScheduleProvider.VIVACRM,
            external_id="AsLVD1",
            booking_url="https://tennis-marfino.ru/booking",
            config={"master_service_id": "ms-1"},
            is_enabled=True,
        )

    def test_sync_source_deduplicates_and_replaces_slots(self) -> None:
        now = timezone.now()
        tomorrow = timezone.localdate(now) + timedelta(days=1)

        fake_provider = patch(
            "apps.courts.schedule.sync.get_provider",
        )
        with fake_provider as get_prov_mock:
            get_prov_mock.return_value.fetch_slots.return_value = [
                SlotData(
                    date=tomorrow,
                    start_minute=1140,  # 19:00
                    duration_minutes=30,
                    max_duration_minutes=90,
                    court_label="Корт 1",
                    price=Decimal("2500.00"),
                ),
                # Дубликат того же корта и времени с большей длительностью и меньшей ценой
                SlotData(
                    date=tomorrow,
                    start_minute=1140,
                    duration_minutes=30,
                    max_duration_minutes=120,
                    court_label="Корт 1",
                    price=Decimal("2200.00"),
                ),
            ]
            result = sync_source(self.source, days=3, now=now)

        self.assertTrue(result.ok)
        self.assertEqual(result.slots_count, 1)
        self.source.refresh_from_db()
        self.assertEqual(self.source.last_slots_count, 1)
        self.assertEqual(self.source.last_error, "")
        self.assertIsNotNone(self.source.last_synced_at)

        slot = CourtAvailabilitySlot.objects.get(source=self.source)
        self.assertEqual(slot.max_duration_minutes, 120)
        self.assertEqual(slot.price, Decimal("2200.00"))
        self.assertTrue(slot.is_indoor)
        self.assertEqual(slot.surface, "Хард")

    def test_sync_error_keeps_existing_slots_and_records_error(self) -> None:
        now = timezone.now()
        tomorrow = timezone.localdate(now) + timedelta(days=1)
        CourtAvailabilitySlot.objects.create(
            court=self.court,
            source=self.source,
            date=tomorrow,
            start_minute=600,
            duration_minutes=60,
            max_duration_minutes=60,
            court_label="Корт 1",
            synced_at=now,
        )

        with patch("apps.courts.schedule.sync.get_provider") as get_prov_mock:
            get_prov_mock.return_value.fetch_slots.side_effect = ProviderError(
                "HTTP 503"
            )
            result = sync_source(self.source, days=2, now=now)

        self.assertFalse(result.ok)
        self.assertIn("HTTP 503", result.error)
        self.source.refresh_from_db()
        self.assertIn("HTTP 503", self.source.last_error)
        # Существующие слоты не затёрты временным сбоем провайдера
        self.assertEqual(
            CourtAvailabilitySlot.objects.filter(source=self.source).count(), 1
        )

    def test_sync_all_sources_cleans_past_slots_and_command_runs(self) -> None:
        now = timezone.now()
        yesterday = timezone.localdate(now) - timedelta(days=1)
        tomorrow = timezone.localdate(now) + timedelta(days=1)

        CourtAvailabilitySlot.objects.create(
            court=self.court,
            source=self.source,
            date=yesterday,
            start_minute=600,
            duration_minutes=60,
            max_duration_minutes=60,
            synced_at=now,
        )

        with patch("apps.courts.schedule.sync.get_provider") as get_prov_mock:
            get_prov_mock.return_value.fetch_slots.return_value = [
                SlotData(
                    date=tomorrow,
                    start_minute=600,
                    duration_minutes=60,
                    max_duration_minutes=60,
                    court_label="Корт 2",
                )
            ]
            out = StringIO()
            call_command(
                "sync_court_schedules", "--days", "3", "--workers", "1", stdout=out
            )

        self.assertIn("[OK]", out.getvalue())
        self.assertFalse(CourtAvailabilitySlot.objects.filter(date=yesterday).exists())
        self.assertEqual(CourtAvailabilitySlot.objects.filter(date=tomorrow).count(), 1)

        # Dry-run не обращается к провайдеру
        dry_out = StringIO()
        call_command("sync_court_schedules", "--dry-run", stdout=dry_out)
        self.assertIn("Dry-run", dry_out.getvalue())
        self.assertIn("AsLVD1", dry_out.getvalue())

    def test_detect_command_creates_supported_sources_idempotently(self) -> None:
        club = _make_court(
            name="Fly Tennis",
            slug="fly-tennis",
            website="https://fly-tennis.ru/",
        )
        detected_items = [
            DetectedScheduleSource(
                provider=CourtScheduleProvider.YCLIENTS,
                external_id="971026",
                booking_url="https://n971026.yclients.com/",
                supported=True,
                note="YCLIENTS форма",
            ),
            DetectedScheduleSource(
                provider=CourtScheduleProvider.RESERVI,
                external_id="14d225bc-2d69-40c9-92be-f949252fd250",
                booking_url="https://fly-tennis.ru/",
                supported=True,
                note="1С:Фитнес / Reservi (площадок аренды: 6)",
            ),
            DetectedScheduleSource(
                provider="mobifitness",
                external_id="784266",
                booking_url="https://fly-tennis.ru/",
                supported=False,
                note="Mobifitness info",
            ),
        ]

        with patch(
            "apps.courts.management.commands.detect_court_schedule_sources."
            "detect_schedule_sources_for_url",
            return_value=detected_items,
        ):
            out1 = StringIO()
            call_command(
                "detect_court_schedule_sources",
                "--court-id",
                str(club.pk),
                "--create",
                stdout=out1,
            )
            out2 = StringIO()
            call_command(
                "detect_court_schedule_sources",
                "--court-id",
                str(club.pk),
                "--create",
                stdout=out2,
            )

        self.assertIn("[СОЗДАН]", out1.getvalue())
        self.assertIn("[уже есть]", out2.getvalue())
        self.assertEqual(
            CourtScheduleSource.objects.filter(
                court=club,
                provider=CourtScheduleProvider.YCLIENTS,
                external_id="971026",
            ).count(),
            1,
        )
        self.assertEqual(
            CourtScheduleSource.objects.filter(
                court=club,
                provider=CourtScheduleProvider.RESERVI,
                external_id="14d225bc-2d69-40c9-92be-f949252fd250",
            ).count(),
            1,
        )
        self.assertFalse(
            CourtScheduleSource.objects.filter(provider="mobifitness").exists()
        )

    def test_detect_command_only_without_sources_and_sync(self) -> None:
        existing_club = _make_court(
            name="Уже Подключён",
            slug="already-linked",
            website="https://already-linked.ru/",
        )
        CourtScheduleSource.objects.create(
            court=existing_club,
            provider=CourtScheduleProvider.FINDSPORT,
            external_id="1234",
            is_enabled=True,
        )
        new_club = _make_court(
            name="Новый Клуб",
            slug="new-club",
            website="https://new-club.ru/",
        )
        detected_item = DetectedScheduleSource(
            provider=CourtScheduleProvider.YCLIENTS,
            external_id="999888",
            booking_url="https://n999888.yclients.com/",
            supported=True,
            note="YCLIENTS форма",
        )
        fake_sync_result = MagicMock(ok=True, slots_count=12)

        with (
            patch(
                "apps.courts.management.commands.detect_court_schedule_sources."
                "detect_schedule_sources_for_url",
                return_value=[detected_item],
            ) as mock_detect,
            patch(
                "apps.courts.management.commands.detect_court_schedule_sources."
                "sync_all_sources",
                return_value=[fake_sync_result],
            ) as mock_sync,
        ):
            out = StringIO()
            call_command(
                "detect_court_schedule_sources",
                "--create",
                "--only-without-sources",
                "--sync",
                stdout=out,
            )

        mock_detect.assert_called_once_with("https://new-club.ru/")
        mock_sync.assert_called_once_with(court_ids=[new_club.pk], max_workers=4)
        self.assertTrue(
            CourtScheduleSource.objects.filter(
                court=new_club,
                provider=CourtScheduleProvider.YCLIENTS,
                external_id="999888",
            ).exists()
        )
        self.assertIn("Синхронизировано источников: 1/1, слотов: 12.", out.getvalue())

    def test_sync_source_reservi_persists_slots(self) -> None:
        club = _make_court(
            name="WeGym Мытищи",
            slug="wegym-mytishchi",
            website="https://wegym.ru/tennis/mytishchi/",
        )
        source = CourtScheduleSource.objects.create(
            court=club,
            provider=CourtScheduleProvider.RESERVI,
            external_id="14d225bc-2d69-40c9-92be-f949252fd250",
            booking_url="https://wegym.ru/tennis/mytishchi/",
            is_enabled=True,
        )
        now = timezone.now()
        today = timezone.localdate(now)

        resp_init = MagicMock()
        resp_init.raise_for_status.return_value = None
        resp_init.json.return_value = {
            "error": False,
            "page_data": {
                "club": {"id": "club-1"},
                "rental_rooms": {
                    "room-1": {
                        "id": "room-1",
                        "title": "Теннисный Корт 1",
                        "price": 2200,
                    }
                },
            },
        }
        resp_room = MagicMock()
        resp_room.raise_for_status.return_value = None
        resp_room.json.return_value = {
            "error": False,
            "page_data": {
                "start_week_day": today.strftime("%d-%m-%Y"),
                "count_week": 1,
                "schedule_table": [
                    {
                        "18:00": {
                            "1": [
                                {
                                    "time": "18:00",
                                    "date_time": f"{today.isoformat()} 18:00",
                                    "seance_length": 60,
                                    "price": 3200,
                                    "is_busy": False,
                                }
                            ]
                        },
                        "19:00": {
                            "1": [
                                {
                                    "time": "19:00",
                                    "date_time": f"{today.isoformat()} 19:00",
                                    "seance_length": 60,
                                    "price": 3200,
                                    "is_busy": False,
                                }
                            ]
                        },
                    }
                ],
            },
        }
        session = MagicMock()
        session.post.side_effect = [resp_init, resp_room]

        result = sync_source(source, days=2, now=now, session=session)

        self.assertTrue(result.ok)
        self.assertEqual(result.slots_count, 2)
        slots = list(
            CourtAvailabilitySlot.objects.filter(source=source).order_by("start_minute")
        )
        self.assertEqual(len(slots), 2)
        self.assertEqual(slots[0].court_label, "Теннисный Корт 1")
        self.assertEqual(slots[0].start_minute, 1080)
        self.assertEqual(slots[0].max_duration_minutes, 120)
        self.assertEqual(slots[0].price, Decimal("3200.00"))
        self.assertTrue(slots[0].is_indoor)


class CourtScheduleViewsTestCase(TestCase):
    """Тесты отображения и фильтрации онлайн-расписания в каталоге и на странице корта."""

    def setUp(self) -> None:
        self.now = timezone.now()
        self.tomorrow = timezone.localdate(self.now) + timedelta(days=1)
        self.day_after = timezone.localdate(self.now) + timedelta(days=2)

        self.club_online = _make_court(
            name="Клуб Онлайн",
            slug="club-online",
            city="Москва",
            website="https://club-online.ru/",
        )
        self.club_offline = _make_court(
            name="Клуб Без Виджета",
            slug="club-offline",
            city="Москва",
        )
        self.source = CourtScheduleSource.objects.create(
            court=self.club_online,
            provider=CourtScheduleProvider.FINDSPORT,
            external_id="5154",
            booking_url="https://findsport.ru/playground/5154",
            is_enabled=True,
            last_synced_at=self.now - timedelta(minutes=5),
            last_slots_count=2,
        )

    def _add_slot(
        self,
        *,
        slot_date=None,
        start_minute: int = 1140,
        max_duration: int = 120,
        court_label: str = "Корт 1",
        price: Decimal | None = Decimal("3500.00"),
        synced_at: datetime | None = None,
    ) -> CourtAvailabilitySlot:
        return CourtAvailabilitySlot.objects.create(
            court=self.club_online,
            source=self.source,
            date=slot_date or self.tomorrow,
            start_minute=start_minute,
            duration_minutes=30,
            max_duration_minutes=max_duration,
            court_label=court_label,
            price=price,
            synced_at=synced_at or (self.now - timedelta(minutes=5)),
        )

    def test_catalog_hides_schedule_bar_when_no_fresh_slots(self) -> None:
        response = self.client.get(reverse("court_list"), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "courts-schedule-bar")
        self.assertContains(response, "Клуб Онлайн")
        self.assertContains(response, "Клуб Без Виджета")

    def test_catalog_shows_schedule_chips_and_filters_by_online_date_time_duration(
        self,
    ) -> None:
        # Утренний короткий слот (1 час) и вечерний длинный слот (2 часа)
        self._add_slot(
            slot_date=self.tomorrow,
            start_minute=540,  # 09:00
            max_duration=60,
            court_label="Корт 1",
        )
        self._add_slot(
            slot_date=self.tomorrow,
            start_minute=1140,  # 19:00
            max_duration=120,
            court_label="Корт 2",
        )

        # Общий каталог показывает панель расписания и превью слотов на карточке
        all_resp = self.client.get(reverse("court_list"), secure=True)
        self.assertEqual(all_resp.status_code, 200)
        self.assertContains(all_resp, "courts-schedule-bar")
        self.assertContains(all_resp, "court-card__schedule")
        self.assertContains(all_resp, "09:00")
        self.assertContains(all_resp, "19:00")

        # Фильтр online=1 оставляет только клуб со свободными слотами
        online_resp = self.client.get(
            reverse("court_list"),
            {"online": "1"},
            secure=True,
        )
        self.assertContains(online_resp, "Клуб Онлайн")
        self.assertNotContains(online_resp, "Клуб Без Виджета")

        # Фильтр по дате, вечеру и длительности от 2 часов находит 19:00
        evening_resp = self.client.get(
            reverse("court_list"),
            {
                "date": self.tomorrow.isoformat(),
                "time": "evening",
                "duration": "120",
            },
            secure=True,
        )
        self.assertContains(evening_resp, "Клуб Онлайн")
        self.assertContains(evening_resp, "19:00")
        self.assertNotContains(evening_resp, "09:00")

        # Фильтр «утро + от 2 часов» ничего не находит (утренний слот только 1 ч)
        morning_2h = self.client.get(
            reverse("court_list"),
            {
                "date": self.tomorrow.isoformat(),
                "time": "morning",
                "duration": "120",
            },
            secure=True,
        )
        self.assertNotContains(morning_2h, "Клуб Онлайн")
        self.assertContains(morning_2h, "Корты не найдены.")

    def test_stale_slots_are_hidden_on_catalog_and_detail(self) -> None:
        stale_time = self.now - timedelta(hours=5)
        self.source.last_synced_at = stale_time
        self.source.save(update_fields=["last_synced_at"])
        self._add_slot(synced_at=stale_time)

        list_resp = self.client.get(reverse("court_list"), {"online": "1"}, secure=True)
        self.assertNotContains(list_resp, "Клуб Онлайн")

        detail_resp = self.client.get(
            reverse("court_detail", kwargs={"slug": self.club_online.slug}),
            secure=True,
        )
        self.assertEqual(detail_resp.status_code, 200)
        self.assertNotContains(detail_resp, 'id="court-schedule"')

    def test_court_detail_renders_interactive_schedule_and_disclaimer(self) -> None:
        self._add_slot(
            slot_date=self.tomorrow,
            start_minute=1140,  # 19:00
            max_duration=120,
            court_label="Корт 3",
            price=Decimal("2800.00"),
        )
        self._add_slot(
            slot_date=self.day_after,
            start_minute=600,  # 10:00
            max_duration=60,
            court_label="Корт 1",
            price=Decimal("2400.00"),
        )

        response = self.client.get(
            reverse("court_detail", kwargs={"slug": self.club_online.slug}),
            {"date": self.day_after.isoformat()},
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="court-schedule"')
        self.assertContains(response, "Свободное время онлайн")
        self.assertContains(response, "На сайт клуба")
        self.assertContains(response, "https://findsport.ru/playground/5154")
        self.assertContains(response, "обновлено")
        self.assertContains(response, "19:00")
        self.assertContains(response, "10:00")
        self.assertContains(response, "Свободный слот может быть уже занят")
        self.assertEqual(
            response.context["schedule"]["active_date_iso"],
            self.day_after.isoformat(),
        )


class CourtScheduleConfigAndAdminTestCase(TestCase):
    """Проверка регистрации cron-задачи, настроек и Django Admin."""

    def test_cronjob_and_freshness_setting_registered(self) -> None:
        from apps.core.management.commands.run_minute_cron_tasks import (
            PERIODIC_CRON_SCHEDULE,
        )

        self.assertIn((15, "sync_court_schedules"), PERIODIC_CRON_SCHEDULE)
        self.assertIn(
            (
                "20 3 * * *",
                "django.core.management.call_command",
                ["detect_court_schedule_sources"],
                {"create": True, "only_without_sources": True, "sync": True},
            ),
            django_settings.CRONJOBS,
        )
        self.assertGreaterEqual(django_settings.COURT_SCHEDULE_FRESHNESS_MINUTES, 15)

    def test_admin_registration(self) -> None:
        self.assertIn(CourtScheduleSource, admin.site._registry)
        self.assertIn(CourtAvailabilitySlot, admin.site._registry)
        self.assertIn(CourtScheduleSourceInline, CourtAdmin.inlines)
        self.assertIn("detect_schedule_sources_for_selected_courts", CourtAdmin.actions)
        self.assertIn("sync_schedules_for_selected_courts", CourtAdmin.actions)

    def test_admin_schedule_changelist_and_change_views_render(self) -> None:
        """Список источников, карточка источника и список слотов открываются без ошибок."""
        superuser = User.objects.create_superuser(
            email="courts-schedule-admin@example.test",
            password="test-only-password",
        )
        self.client.force_login(superuser)

        court = _make_court(name="Клуб Админка", slug="club-adminka")
        now = timezone.now()
        source_ok = CourtScheduleSource.objects.create(
            court=court,
            name="Основной",
            provider=CourtScheduleProvider.FINDSPORT,
            external_id="1001",
            booking_url="https://findsport.ru/playground/1001",
            last_synced_at=now,
            last_slots_count=1,
        )
        CourtScheduleSource.objects.create(
            court=court,
            name="С ошибкой",
            provider=CourtScheduleProvider.VIVACRM,
            external_id="err-alias",
            booking_url="https://club.example/book",
            last_synced_at=now,
            last_error="HTTP 502",
        )
        CourtScheduleSource.objects.create(
            court=court,
            name="Новый",
            provider=CourtScheduleProvider.YCLIENTS,
            external_id="2002",
            booking_url="https://yclients.com/company/2002",
        )
        CourtAvailabilitySlot.objects.create(
            court=court,
            source=source_ok,
            date=timezone.localdate() + timedelta(days=1),
            start_minute=600,
            max_duration_minutes=60,
            court_label="Корт 1",
            price=Decimal("2000.00"),
            is_indoor=True,
            synced_at=now,
        )

        changelist = self.client.get(
            reverse("admin:courts_courtschedulesource_changelist"), secure=True
        )
        self.assertEqual(changelist.status_code, 200)
        self.assertContains(changelist, "OK")
        self.assertContains(changelist, "Ошибка")
        self.assertContains(changelist, "Ожидает")

        change_view = self.client.get(
            reverse("admin:courts_courtschedulesource_change", args=[source_ok.pk]),
            secure=True,
        )
        self.assertEqual(change_view.status_code, 200)

        slots_list = self.client.get(
            reverse("admin:courts_courtavailabilityslot_changelist"), secure=True
        )
        self.assertEqual(slots_list.status_code, 200)
        self.assertContains(slots_list, "10:00")

        court_change = self.client.get(
            reverse("admin:courts_court_change", args=[court.pk]), secure=True
        )
        self.assertEqual(court_change.status_code, 200)
        self.assertContains(court_change, "_save_and_detect_schedule")
        self.assertContains(court_change, "Сохранить и найти расписание")

    def test_admin_save_and_detect_schedule_button_creates_source_and_syncs(
        self,
    ) -> None:
        """Кнопка «Сохранить и найти расписание» ищет виджет и сразу синхронизирует слоты."""
        superuser = User.objects.create_superuser(
            email="courts-save-detect-admin@example.test",
            password="test-only-password",
        )
        self.client.force_login(superuser)
        court = _make_court(
            name="Клуб Кнопка",
            slug="club-knopka",
            website="https://club-knopka.ru/",
        )
        detected_item = DetectedScheduleSource(
            provider=CourtScheduleProvider.LUNDAPADEL,
            external_id="c731da55-110d-44ff-80b1-1f16f1ebfe79",
            booking_url="https://club-knopka.ru/",
            config={"sport_type": "TENNIS"},
            supported=True,
            note="LundaPadel (TENNIS)",
        )
        fake_sync_result = MagicMock(ok=True, slots_count=16)

        url = reverse("admin:courts_court_change", args=[court.pk])
        post_data = {
            "name": court.name,
            "slug": court.slug,
            "city": court.city,
            "address": court.address,
            "district": "",
            "region": court.region or "",
            "geo_area": court.geo_area or "",
            "description": "",
            "venue_sport": court.venue_sport,
            "courts_count": "2",
            "phone": "",
            "working_hours": "",
            "whatsapp": "",
            "website": "https://club-knopka.ru/",
            "is_active": "on",
            "photos-TOTAL_FORMS": "0",
            "photos-INITIAL_FORMS": "0",
            "photos-MIN_NUM_FORMS": "0",
            "photos-MAX_NUM_FORMS": "4",
            "schedule_sources-TOTAL_FORMS": "0",
            "schedule_sources-INITIAL_FORMS": "0",
            "schedule_sources-MIN_NUM_FORMS": "0",
            "schedule_sources-MAX_NUM_FORMS": "1000",
            "_save_and_detect_schedule": "Сохранить и найти расписание",
        }

        with (
            patch(
                "apps.courts.admin.detect_schedule_sources_for_url",
                return_value=[detected_item],
            ) as mock_detect,
            patch(
                "apps.courts.admin.sync_all_sources",
                return_value=[fake_sync_result],
            ) as mock_sync,
        ):
            resp = self.client.post(url, post_data, secure=True)

        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["Location"], url)
        mock_detect.assert_called_once_with("https://club-knopka.ru/")
        mock_sync.assert_called_once_with(court_ids=[court.pk], max_workers=2)
        self.assertTrue(
            CourtScheduleSource.objects.filter(
                court=court,
                provider=CourtScheduleProvider.LUNDAPADEL,
                external_id="c731da55-110d-44ff-80b1-1f16f1ebfe79",
            ).exists()
        )

    def test_go2sport_sync_persists_slots(self) -> None:
        court = _make_court(
            name="Go2Sport Клуб",
            slug="go2sport-club",
            website="https://go2sport.ru/clubs/padel-pro/",
        )
        source = CourtScheduleSource.objects.create(
            court=court,
            provider=CourtScheduleProvider.GO2SPORT,
            external_id="24095",
            booking_url="https://go2sport.ru/clubs/padel-pro/",
            config={"club_slug": "padel-pro"},
            is_enabled=True,
        )
        now = timezone.make_aware(datetime(2026, 12, 20, 8, 0))
        fake_resp = MagicMock()
        fake_resp.ok = True
        fake_resp.raise_for_status.return_value = None
        fake_resp.json.return_value = {
            "type": "ok",
            "data": {
                "date_w": 0,
                "schedule": {"from": 36000, "to": 43200},  # 10:00..12:00
                "places": [
                    {
                        "id": 1947,
                        "name": "Корт №1",
                        "interval": 60,
                        "sale_type": "rent_place",
                        "prices": [
                            {
                                "days_type": "5",
                                "dt_from": 0,
                                "dt_to": 0,
                                "time_from": 36000,
                                "time_to": 43200,
                                "price": "3200",
                                "is_active": "true",
                            }
                        ],
                    }
                ],
                "book": [],
                "group_trainings": [],
                "sale_price_offers": [],
            },
        }
        session = MagicMock()
        session.get.return_value = fake_resp

        result = sync_source(source, days=1, now=now, session=session)
        self.assertTrue(result.ok)
        self.assertEqual(result.slots_count, 2)
        slots = list(
            CourtAvailabilitySlot.objects.filter(source=source).order_by("start_minute")
        )
        self.assertEqual([s.start_minute for s in slots], [600, 660])
        self.assertEqual([s.price for s in slots], [Decimal("3200.00")] * 2)

    def test_candidate_admin_redetect_schedule_sources_action(self) -> None:
        superuser = User.objects.create_superuser(
            email="admin_candidate_redetect@example.com",
            password="Password123!",
            first_name="Admin",
            last_name="Redetect",
        )
        self.client.force_login(superuser)
        run = CourtDiscoveryRun.objects.create(city="Санкт-Петербург")
        candidate = CourtDiscoveryCandidate.objects.create(
            run=run,
            external_id="2gis-alex-1",
            name="Alex Club",
            city="Санкт-Петербург",
            website="https://alexclub.ru/",
            detected_schedule_sources=[
                {
                    "provider": "mobifitness",
                    "external_id": "detected",
                    "supported": False,
                    "note": "Mobifitness (обнаружен, адаптер не подключён)",
                }
            ],
        )
        detected_item = DetectedScheduleSource(
            provider=CourtScheduleProvider.RESERVI,
            external_id="6b2bd03b-7620-4733-a713-c6c31e8deaca",
            booking_url="https://alexclub.ru/lichnij-kabinet.html/",
            config={"exclude_keywords": ["фитнес", "бадминтон"]},
            supported=True,
            note="1С:Фитнес / Reservi (кортов: 9 из 22 площадок)",
        )
        changelist_url = reverse("admin:courts_courtdiscoverycandidate_changelist")
        with patch(
            "apps.courts.admin.detect_schedule_sources_for_url",
            return_value=[detected_item],
        ) as mock_detect:
            resp = self.client.post(
                changelist_url,
                {
                    "action": "redetect_schedule_sources_for_selected_candidates",
                    "_selected_action": [str(candidate.pk)],
                },
                secure=True,
            )

        self.assertEqual(resp.status_code, 302)
        mock_detect.assert_called_once_with("https://alexclub.ru/")
        candidate.refresh_from_db()
        self.assertEqual(len(candidate.detected_schedule_sources), 1)
        self.assertTrue(candidate.detected_schedule_sources[0]["supported"])
        self.assertEqual(
            candidate.detected_schedule_sources[0]["provider"],
            CourtScheduleProvider.RESERVI,
        )
        self.assertEqual(
            candidate.detected_schedule_sources[0]["config"],
            {"exclude_keywords": ["фитнес", "бадминтон"]},
        )
