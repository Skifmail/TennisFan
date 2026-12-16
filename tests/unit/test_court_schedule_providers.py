"""Модульные тесты провайдеров онлайн-расписания кортов и автодетектора виджетов."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

from django.test import SimpleTestCase

from apps.courts.models import CourtScheduleProvider
from apps.courts.schedule.detector import detect_schedule_sources_from_html
from apps.courts.schedule.providers.base import (
    compute_continuous_durations,
    parse_hhmm_to_minutes,
    parse_iso_duration_minutes,
)
from apps.courts.schedule.providers.findsport import (
    FindSportProvider,
    extract_findsport_view_payload,
)
from apps.courts.schedule.providers.vivacrm import (
    VivaCrmProvider,
    extract_vivacrm_widget_params,
)
from apps.courts.schedule.providers.yclients import YclientsProvider


def _mock_response(
    *, text: str = "", json_data=None, status_code: int = 200
) -> MagicMock:
    """Создать заглушку ответа requests.Response."""
    resp = MagicMock()
    resp.status_code = status_code
    resp.ok = 200 <= status_code < 400
    resp.text = text
    resp.json.return_value = json_data
    resp.raise_for_status.return_value = None
    return resp


class ScheduleHelpersTestCase(SimpleTestCase):
    """Тесты базовых хелперов парсинга времени и непрерывных интервалов."""

    def test_parse_hhmm_and_iso_duration(self) -> None:
        self.assertEqual(parse_hhmm_to_minutes("07:30"), 450)
        self.assertEqual(parse_hhmm_to_minutes("2026-12-17T19:00:00+03:00"), 1140)
        self.assertIsNone(parse_hhmm_to_minutes("25:00"))
        self.assertEqual(parse_iso_duration_minutes("PT2H"), 120)
        self.assertEqual(parse_iso_duration_minutes("PT1H30M"), 90)
        self.assertEqual(parse_iso_duration_minutes("PT30M"), 30)
        self.assertIsNone(parse_iso_duration_minutes("invalid"))

    def test_compute_continuous_durations(self) -> None:
        # 10:00, 10:30, 11:00, 11:30 (2 часа подряд) и отдельно 14:00 (30 мин)
        durations = compute_continuous_durations(
            [600, 630, 660, 690, 840],
            step_minutes=30,
        )
        self.assertEqual(
            durations,
            {600: 120, 630: 90, 660: 60, 690: 30, 840: 30},
        )


class FindSportProviderTestCase(SimpleTestCase):
    """Тесты парсинга HTML и занятости FindSport."""

    def test_extract_payload_handles_braces_in_strings(self) -> None:
        payload_obj = {
            "schedules": [{"id": 10, "name": 'Корт "А" {хард}', "typeName": "корт"}],
            "basket": {"config": {"schedule_start": 32400, "schedule_finish": 39600}},
        }
        html = (
            "<html><script>"
            f"var view = new pagesPlaygroundView({json.dumps(payload_obj, ensure_ascii=False)});"
            "</script></html>"
        )
        parsed = extract_findsport_view_payload(html)
        self.assertEqual(parsed["schedules"][0]["id"], 10)
        self.assertIn("{хард}", parsed["schedules"][0]["name"])

    def test_fetch_slots_filters_booked_and_calculates_prices(self) -> None:
        # Четверг 2026-12-17 -> weekday()=3 -> FindSport bit = 1 << ((3+1)%7) = 16
        target_day = date(2026, 12, 17)
        view_payload = {
            "schedules": [
                {"id": 101, "name": "корт 1", "typeName": "корт"},
                {"id": 102, "name": "детский корт", "typeName": "корт"},
            ],
            "basket": {
                "config": {
                    "schedule_start": 18 * 3600,  # 18:00
                    "schedule_finish": 21 * 3600,  # 21:00
                    "step": 1800,  # 30 мин
                    "min_booking_interval": 3600,  # минимум 1 час
                    "weight": 12,
                }
            },
            "priceManagerData": {
                "prices": [
                    {
                        "weekdays": 16,  # Четверг
                        "part": 12,
                        "start": 18 * 3600,
                        "finish": 20 * 3600,
                        "outer": 4000,
                        "season": {
                            "periodStart": "2026-09-01",
                            "periodFinish": "2027-06-01",
                        },
                    },
                    {
                        "weekdays": 16,
                        "part": 12,
                        "start": 20 * 3600,
                        "finish": 23 * 3600,
                        "outer": 5000,
                        "season": {
                            "periodStart": "2026-09-01",
                            "periodFinish": "2027-06-01",
                        },
                    },
                ]
            },
        }
        page_html = (
            f"<script>new pagesPlaygroundView({json.dumps(view_payload)});</script>"
        )
        # На корте 101 занято 18:30 (вес 12), поэтому 18:00 свободно только 30 мин (< min 60 -> отброшено),
        # а 19:00..21:00 свободно целиком (2 часа подряд).
        booked_map = {
            "2026-12-17": {
                "18:30": {"101": 12},
            }
        }

        session = MagicMock()
        session.get.side_effect = [
            _mock_response(text=page_html),
            _mock_response(json_data=booked_map),
        ]

        source = SimpleNamespace(
            external_id="5154",
            config={"exclude_keywords": ["детский"]},
            booking_url="",
            court=SimpleNamespace(website=""),
        )

        slots = FindSportProvider().fetch_slots(
            source, target_day, target_day, session=session
        )

        # Ожидаем слоты: 19:00 (max 120, 4000₽), 19:30 (max 90, 4500₽), 20:00 (max 60, 5000₽).
        # 20:30 имеет max 30 мин < 60 -> не попадает; 18:00 имеет max 30 мин -> не попадает.
        self.assertEqual([s.start_minute for s in slots], [1140, 1170, 1200])
        self.assertEqual([s.max_duration_minutes for s in slots], [120, 90, 60])
        self.assertEqual(
            [s.price for s in slots],
            [Decimal("4000.00"), Decimal("4500.00"), Decimal("5000.00")],
        )
        self.assertTrue(all(s.court_label == "корт 1" for s in slots))


class VivaCrmProviderTestCase(SimpleTestCase):
    """Тесты провайдера VivaCRM."""

    def test_extract_widget_params(self) -> None:
        js = 'const initConfig = {"tenantKey":"AsLVD1","masterServiceId":"1240409f-bcbb-4ffd-927b-d9ec1bfa0301"};'
        self.assertEqual(
            extract_vivacrm_widget_params(js),
            ("AsLVD1", "1240409f-bcbb-4ffd-927b-d9ec1bfa0301"),
        )

    def test_fetch_slots_via_widget_url_and_api(self) -> None:
        target_day = date(2026, 12, 17)
        session = MagicMock()
        session.get.side_effect = [
            _mock_response(text='{"tenantKey":"AsLVD1","masterServiceId":"ms-uuid-1"}'),
            _mock_response(json_data=[{"id": "studio-1", "name": "Марфино"}]),
            _mock_response(
                json_data=[
                    {
                        "name": "Аренда",
                        "subServices": [{"id": "sub-1", "name": "Аренда корта"}],
                    }
                ]
            ),
        ]
        session.post.return_value = _mock_response(
            json_data={
                "byTrainer": {
                    "NO_TRAINER": {
                        "slots": [
                            [
                                {
                                    "timeFrom": "19:00",
                                    "timeTo": "19:30",
                                    "roomName": "Корт 3",
                                    "availableDuration": "PT2H",
                                    "price": {"from": 2400},
                                },
                                {
                                    "timeFrom": "20:00",
                                    "timeTo": "20:30",
                                    "roomName": "Сквош 1",
                                    "availableDuration": "PT1H",
                                    "price": {"from": 1800},
                                },
                            ]
                        ]
                    }
                }
            }
        )

        source = SimpleNamespace(
            external_id="https://supadb.vivacrm.ru/storage/v1/object/public/widgets/demo.js",
            config={"exclude_keywords": ["сквош"]},
            booking_url="https://tennis-marfino.ru/",
            court=SimpleNamespace(website="https://tennis-marfino.ru/"),
        )

        slots = VivaCrmProvider().fetch_slots(
            source, target_day, target_day, session=session
        )
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0].start_minute, 1140)
        self.assertEqual(slots[0].max_duration_minutes, 120)
        self.assertEqual(slots[0].court_label, "Корт 3")
        self.assertEqual(slots[0].price, Decimal("2400.00"))


class YclientsProviderTestCase(SimpleTestCase):
    """Тесты провайдера YCLIENTS."""

    def test_fetch_slots_resolves_form_and_computes_durations(self) -> None:
        target_day = date(2026, 12, 17)
        session = MagicMock()
        session.get.side_effect = [
            # bookform/971026
            _mock_response(json_data={"data": {"company_id": 900772}}),
            # book_staff/900772
            _mock_response(
                json_data={
                    "data": [
                        {"id": 11, "name": "Корт 1", "bookable": True},
                        {"id": 12, "name": "Детский корт", "bookable": True},
                        {"id": 13, "name": "Закрытый корт", "bookable": False},
                    ]
                }
            ),
            # book_dates/900772?staff_id=11
            _mock_response(
                json_data={"data": {"booking_dates": ["2026-12-17", "2026-12-18"]}}
            ),
        ]
        session.post.return_value = _mock_response(
            json_data={
                "data": [
                    {
                        "attributes": {
                            "time": "10:00",
                            "datetime": "2026-12-17T10:00:00+03:00",
                            "is_bookable": True,
                        }
                    },
                    {
                        "attributes": {
                            "time": "10:30",
                            "datetime": "2026-12-17T10:30:00+03:00",
                            "is_bookable": True,
                        }
                    },
                    {
                        "attributes": {
                            "time": "11:00",
                            "datetime": "2026-12-17T11:00:00+03:00",
                            "is_bookable": True,
                        }
                    },
                    {
                        "attributes": {
                            "time": "14:00",
                            "datetime": "2026-12-17T14:00:00+03:00",
                            "is_bookable": False,
                        }
                    },
                ]
            }
        )

        source = SimpleNamespace(
            external_id="971026",
            config={"exclude_keywords": ["детский"], "price_per_hour": 3200},
            booking_url="",
            court=SimpleNamespace(website="https://fly-tennis.ru/"),
        )

        slots = YclientsProvider().fetch_slots(
            source, target_day, target_day, session=session
        )

        # 10:00 (90 мин), 10:30 (60 мин); 11:00 (30 мин < min 60 -> отброшен); 14:00 (not bookable)
        self.assertEqual([s.start_minute for s in slots], [600, 630])
        self.assertEqual([s.max_duration_minutes for s in slots], [90, 60])
        self.assertEqual(slots[0].court_label, "Корт 1")
        self.assertEqual(slots[0].price, Decimal("3200.00"))


class WidgetDetectorTestCase(SimpleTestCase):
    """Тесты автоопределения виджетов бронирования в HTML клубов."""

    def test_detects_all_supported_and_info_widgets_and_ignores_comments(self) -> None:
        widget_js_url = (
            "https://supadb.vivacrm.ru/storage/v1/object/public/widgets/"
            "11111111-2222-3333-4444-555555555555.js"
        )
        html = f"""
        <html>
          <head>
            <!-- <script src="https://w111111.yclients.com/widgetJS"></script> -->
            <script src="{widget_js_url}"></script>
            <script src="https://w971026.yclients.com/widgetJS"></script>
            <script src="https://reservi.ru/widget-fit1c/main.js"></script>
          </head>
          <body>
            <a href="https://findsport.ru/playground/5154">Бронь</a>
            <script>var salon_id = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee';</script>
          </body>
        </html>
        """
        session = MagicMock()
        session.get.return_value = _mock_response(
            text='initConfig={"tenantKey":"AsLVD1","masterServiceId":"ms-123"}'
        )

        detected = detect_schedule_sources_from_html(
            html,
            page_url="https://club.example.ru/",
            fetch_linked_widgets=True,
            session=session,
        )

        by_provider = {(d.provider, d.external_id): d for d in detected}
        self.assertIn((CourtScheduleProvider.FINDSPORT, "5154"), by_provider)
        self.assertIn((CourtScheduleProvider.VIVACRM, "AsLVD1"), by_provider)
        self.assertEqual(
            by_provider[(CourtScheduleProvider.VIVACRM, "AsLVD1")].config[
                "master_service_id"
            ],
            "ms-123",
        )
        self.assertIn((CourtScheduleProvider.YCLIENTS, "971026"), by_provider)
        # Закомментированный YCLIENTS 111111 не должен попасть в выдачу
        self.assertNotIn((CourtScheduleProvider.YCLIENTS, "111111"), by_provider)
        # Reservi / 1C:Фитнес детектируется как информационный (supported=False)
        self.assertIn(
            ("reservi_1c", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"), by_provider
        )
        self.assertFalse(
            by_provider[
                ("reservi_1c", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
            ].supported
        )
