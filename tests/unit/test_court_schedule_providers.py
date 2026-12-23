"""Модульные тесты провайдеров онлайн-расписания кортов и автодетектора виджетов."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

from django.test import SimpleTestCase

from apps.courts.models import CourtScheduleProvider
from apps.courts.schedule.detector import (
    _find_booking_subpage_urls,
    detect_schedule_sources_for_url,
    detect_schedule_sources_from_html,
)
from apps.courts.schedule.providers import get_provider
from apps.courts.schedule.providers.base import (
    compute_continuous_durations,
    parse_hhmm_to_minutes,
    parse_iso_duration_minutes,
)
from apps.courts.schedule.providers.findsport import (
    FindSportProvider,
    extract_findsport_view_payload,
)
from apps.courts.schedule.providers.go2sport import (
    Go2SportProvider,
    extract_go2sport_club_id,
)
from apps.courts.schedule.providers.lundapadel import (
    LundaPadelProvider,
    _build_lunda_headers,
)
from apps.courts.schedule.providers.reservi import (
    ReserviProvider,
    infer_non_tennis_exclude_keywords,
)
from apps.courts.schedule.providers.s3booking import (
    S3BookingProvider,
    extract_s3booking_services,
    extract_s3booking_site_id,
    is_s3booking_court_service,
    parse_s3booking_time_table,
    s3booking_service_sport,
)
from apps.courts.schedule.providers.vivacrm import (
    VivaCrmProvider,
    extract_vivacrm_widget_params,
)
from apps.courts.schedule.providers.yclients import YclientsProvider
from apps.courts.schedule.types import ProviderError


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


class ReserviProviderTestCase(SimpleTestCase):
    """Тесты провайдера 1С:Фитнес / Reservi (api-fit1c/json/v4/)."""

    def test_provider_is_registered(self) -> None:
        provider = get_provider(CourtScheduleProvider.RESERVI)
        self.assertIsInstance(provider, ReserviProvider)

    def test_fetches_slots_filters_rooms_computes_durations_and_prices(self) -> None:
        day_1 = date(2026, 12, 17)
        day_2 = date(2026, 12, 18)
        session = MagicMock()
        session.post.side_effect = [
            # 1. Инициализация: список комнат аренды
            _mock_response(
                json_data={
                    "error": False,
                    "mess": "",
                    "page_data": {
                        "club": {"id": "club-uuid-1", "title": "WeGym"},
                        "rental_rooms": {
                            "room-1": {
                                "id": "room-1",
                                "title": "Теннисный Корт 1",
                                "price": 2200,
                            },
                            "room-2": {
                                "id": "room-2",
                                "title": "Баскетбольная площадка",
                                "price": 5000,
                            },
                            "room-3": {
                                "id": "room-3",
                                "title": "Мини-корт №1",
                                "price": 1000,
                            },
                        },
                    },
                }
            ),
            # 2. Сетка расписания только для room-1 (room-2 и room-3 отсечены)
            _mock_response(
                json_data={
                    "error": False,
                    "mess": "",
                    "page_data": {
                        "start_week_day": "16-12-2026",
                        "count_week": 1,
                        "service": {"seance_length": 60},
                        "schedule_table": [
                            {
                                "07:00": {
                                    "1": [
                                        {
                                            "time": "07:00",
                                            "date_time": "2026-12-17 07:00",
                                            "seance_length": 60,
                                            "price": 2200,
                                            "is_busy": False,
                                        },
                                        {
                                            "time": "07:00",
                                            "date_time": "2026-12-18 07:00",
                                            "seance_length": 60,
                                            "price": 2700,
                                            "is_busy": True,
                                        },
                                        # Вне запрошенного диапазона (day_2 + 1)
                                        {
                                            "time": "07:00",
                                            "date_time": "2026-12-19 07:00",
                                            "seance_length": 60,
                                            "price": 2200,
                                            "is_busy": False,
                                        },
                                    ]
                                },
                                "08:00": {
                                    "1": [
                                        {
                                            "time": "08:00",
                                            "date_time": "2026-12-17 08:00",
                                            "seance_length": 60,
                                            "price": 2700,
                                            "is_busy": None,  # как у ТК Руссо
                                        }
                                    ]
                                },
                                "10:00": {
                                    "1": [
                                        {
                                            "time": "10:00",
                                            "date_time": "2026-12-18 10:00",
                                            "seance_length": 60,
                                            "price": None,
                                            "is_busy": False,
                                        }
                                    ]
                                },
                            }
                        ],
                    },
                }
            ),
        ]

        source = SimpleNamespace(
            external_id="14d225bc-2d69-40c9-92be-f949252fd250",
            config={"exclude_keywords": ["баскетбол", "мини"]},
            booking_url="",
            court=SimpleNamespace(website="https://wegym.ru/tennis/mytishchi/"),
        )

        provider = ReserviProvider()
        provider.retry_delay = 0
        slots = provider.fetch_slots(source, day_1, day_2, session=session)

        # Запрос должен был уйти только 2 раза: init + 1 подходящая комната
        self.assertEqual(session.post.call_count, 2)
        self.assertEqual(len(slots), 3)
        # 17 дек: 07:00 (120 мин, 2200), 08:00 (60 мин, 2700)
        self.assertEqual(slots[0].date, day_1)
        self.assertEqual(slots[0].start_minute, 420)
        self.assertEqual(slots[0].max_duration_minutes, 120)
        self.assertEqual(slots[0].price, Decimal("2200.00"))
        self.assertEqual(slots[0].court_label, "Теннисный Корт 1")

        self.assertEqual(slots[1].date, day_1)
        self.assertEqual(slots[1].start_minute, 480)
        self.assertEqual(slots[1].max_duration_minutes, 60)
        self.assertEqual(slots[1].price, Decimal("2700.00"))

        # 18 дек: 07:00 занят, 10:00 свободен без цены (price=None, без автоподмены room.price)
        self.assertEqual(slots[2].date, day_2)
        self.assertEqual(slots[2].start_minute, 600)
        self.assertEqual(slots[2].max_duration_minutes, 60)
        self.assertIsNone(slots[2].price)

    def test_fetches_uncovered_days_via_filter_day_and_supports_half_hour_step(
        self,
    ) -> None:
        session = MagicMock()
        session.post.side_effect = [
            # init
            _mock_response(
                json_data={
                    "error": False,
                    "page_data": {
                        "club": {"id": "club-1"},
                        "rental_rooms": [
                            {"id": "room-1", "title": "Корт 1", "price": 1500}
                        ],
                    },
                }
            ),
            # неделя 14..20 дек (не покрывает 21 дек)
            _mock_response(
                json_data={
                    "error": False,
                    "page_data": {
                        "start_week_day": "14-12-2026",
                        "count_week": 1,
                        "schedule_table": [
                            {
                                "10:00": {
                                    "1": [
                                        {
                                            "time": "10:00",
                                            "date_time": "2026-12-20 10:00",
                                            "seance_length": 60,
                                            "price": None,
                                            "is_busy": False,
                                        },
                                        {
                                            "time": "10:30",
                                            "date_time": "2026-12-20 10:30",
                                            "seance_length": 60,
                                            "price": None,
                                            "is_busy": False,
                                        },
                                    ]
                                }
                            }
                        ],
                    },
                }
            ),
            # добор 21 дек через filter_day=21-12-2026
            _mock_response(
                json_data={
                    "error": False,
                    "page_data": {
                        "start_week_day": "21-12-2026",
                        "count_week": 1,
                        "schedule_table": [
                            {
                                "09:00": {
                                    "1": [
                                        {
                                            "time": "09:00",
                                            "date_time": "2026-12-21 09:00",
                                            "seance_length": 30,
                                            "price": 1500,
                                            "is_busy": False,
                                        },
                                        {
                                            "time": "09:30",
                                            "date_time": "2026-12-21 09:30",
                                            "seance_length": 30,
                                            "price": 1500,
                                            "is_busy": False,
                                        },
                                    ]
                                }
                            }
                        ],
                    },
                }
            ),
        ]

        source = SimpleNamespace(
            external_id="1362fca0-3747-46fb-894d-e6dc16b52608",
            config={"use_room_price_fallback": True},
            booking_url="",
            court=SimpleNamespace(website=""),
        )
        provider = ReserviProvider()
        provider.retry_delay = 0
        slots = provider.fetch_slots(
            source,
            date(2026, 12, 20),
            date(2026, 12, 21),
            session=session,
        )

        self.assertEqual(session.post.call_count, 3)
        third_payload = json.loads(
            session.post.call_args_list[2].kwargs["files"]["json"][1]
        )
        self.assertEqual(third_payload["params"]["filter_day"], "21-12-2026")

        # 20 дек: 10:00 (90 мин), 10:30 (60 мин), цена из room.price=1500 (use_room_price_fallback=True)
        # 21 дек: 09:00 (60 мин, 30-мин цена 1500 -> 3000/ч); 09:30 (30 мин < 60 -> отброшен)
        self.assertEqual(
            [
                (
                    s.date,
                    s.start_minute,
                    s.duration_minutes,
                    s.max_duration_minutes,
                    s.price,
                )
                for s in slots
            ],
            [
                (date(2026, 12, 20), 600, 30, 90, Decimal("1500.00")),
                (date(2026, 12, 20), 630, 30, 60, Decimal("1500.00")),
                (date(2026, 12, 21), 540, 30, 60, Decimal("3000.00")),
            ],
        )

    def test_retries_transient_missing_page_data_and_handles_api_error(self) -> None:
        session = MagicMock()
        session.post.side_effect = [
            # init OK
            _mock_response(
                json_data={
                    "error": False,
                    "page_data": {
                        "club": {"id": "club-1"},
                        "rental_rooms": {"room-1": {"id": "room-1", "title": "Корт 1"}},
                    },
                }
            ),
            # 1-я попытка room-1 без page_data (временный сбой 1С)
            _mock_response(json_data={"error": False, "mess": ""}),
            # 2-я попытка room-1 успешна
            _mock_response(
                json_data={
                    "error": False,
                    "page_data": {
                        "schedule_table": [
                            {
                                "08:00": {
                                    "1": [
                                        {
                                            "time": "08:00",
                                            "date_time": "2026-12-17 08:00",
                                            "seance_length": 60,
                                            "price": 3000,
                                            "is_busy": False,
                                        }
                                    ]
                                }
                            }
                        ]
                    },
                }
            ),
        ]
        source = SimpleNamespace(
            external_id="1362fca0-3747-46fb-894d-e6dc16b52608",
            config={},
            booking_url="",
            court=SimpleNamespace(website=""),
        )
        provider = ReserviProvider()
        provider.retry_delay = 0
        slots = provider.fetch_slots(
            source, date(2026, 12, 17), date(2026, 12, 17), session=session
        )
        self.assertEqual(len(slots), 1)
        self.assertEqual(session.post.call_count, 3)

        # Ошибка неактивной организации -> сразу ProviderError без повторов
        err_session = MagicMock()
        err_session.post.return_value = _mock_response(
            json_data={"error": True, "mess": "1C: Организация не активна"}
        )
        with self.assertRaises(ProviderError) as ctx:
            provider.fetch_slots(
                source, date(2026, 12, 17), date(2026, 12, 17), session=err_session
            )
        self.assertIn("Организация не активна", str(ctx.exception))
        self.assertEqual(err_session.post.call_count, 1)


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
            <a href="https://mobifitness.ru/go/784266">Приложение</a>
            <script>var salon_id = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee';</script>
          </body>
        </html>
        """
        session = MagicMock()
        session.get.return_value = _mock_response(
            text='initConfig={"tenantKey":"AsLVD1","masterServiceId":"ms-123"}'
        )
        session.post.return_value = _mock_response(
            json_data={
                "error": False,
                "page_data": {"rental_rooms": {"r1": {"id": "r1", "title": "Корт №1"}}},
            }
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
        # Reservi / 1C:Фитнес теперь поддерживается при наличии площадок аренды
        self.assertIn(
            (CourtScheduleProvider.RESERVI, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"),
            by_provider,
        )
        self.assertTrue(
            by_provider[
                (CourtScheduleProvider.RESERVI, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
            ].supported
        )
        # Mobifitness остаётся информационным (supported=False)
        self.assertIn(("mobifitness", "detected"), by_provider)
        self.assertFalse(by_provider[("mobifitness", "detected")].supported)

    def test_detects_yclients_loaded_via_yandex_metrika_ytm_tag(self) -> None:
        """Виджет YCLIENTS может подключаться HTML-тегом из YTM-конфигурации Метрики."""
        html = """
        <html>
          <head>
            <script id="json-data" type="application/ld+json">
              {"providerId":"21933","yandexMetrics":["89152163"]}
            </script>
            <script src="/js/main.min.js"></script>
          </head>
        </html>
        """
        ytm_payload = {
            "containerVersion": "1",
            "containerId": 3442421,
            "tags": [
                {
                    "id": "5669962",
                    "type": "html",
                    "data": {
                        "html": (
                            '<script type="text/ytmscript" '
                            'data-ytmsrc="https://w2877600.yclients.ru/widgetJS" '
                            'charset="UTF-8"></script>'
                        )
                    },
                }
            ],
        }
        session = MagicMock()
        session.get.return_value = _mock_response(json_data=ytm_payload)

        detected = detect_schedule_sources_from_html(
            html,
            page_url="https://goldentennisclub.ru/",
            fetch_linked_widgets=True,
            session=session,
        )

        self.assertEqual(len(detected), 1)
        source = detected[0]
        self.assertEqual(source.provider, CourtScheduleProvider.YCLIENTS)
        self.assertEqual(source.external_id, "2877600")
        self.assertEqual(source.booking_url, "https://n2877600.yclients.com/")
        self.assertTrue(source.supported)
        session.get.assert_called_once_with(
            "https://mc.yandex.ru/ytm-config/89152163?wmode=7",
            timeout=20,
        )

    def test_yandex_metrika_tags_not_fetched_when_linked_widgets_disabled(
        self,
    ) -> None:
        html = """
        <html><body><script>ym(12345678, "init", {});</script></body></html>
        """
        session = MagicMock()
        detected = detect_schedule_sources_from_html(
            html,
            page_url="https://club.example.ru/",
            fetch_linked_widgets=False,
            session=session,
        )
        self.assertEqual(detected, [])
        session.get.assert_not_called()

    def test_detects_reservi_v2_v4_attributes_club_id_and_filters_empty_or_inactive(
        self,
    ) -> None:
        html_v2_v4 = """
        <script src="https://reservi.ru/widget-fit1c.v2/js/config.js"
                data-fit-salon-id="1cecf9d5-7567-4315-b488-51051f80c316"></script>
        <script src="https://reservi.ru/widget-fit1c.v4/public/init.js"
                data-fit-apikey="1cecf9d5-7567-4315-b488-51051f80c316"
                data-settings='{"url_data": {"club_id": "c42c5ae1-b072-11ea-91be-0050568b5c63"}}'></script>
        """
        # 1. Без сетевой проверки: извлекается один дедуплицированный источник с club_id
        offline = detect_schedule_sources_from_html(
            html_v2_v4,
            page_url="https://olimpikstar.ru/newschedule",
            fetch_linked_widgets=False,
        )
        self.assertEqual(len(offline), 1)
        self.assertEqual(offline[0].provider, CourtScheduleProvider.RESERVI)
        self.assertEqual(offline[0].external_id, "1cecf9d5-7567-4315-b488-51051f80c316")
        self.assertEqual(
            offline[0].config, {"club_id": "c42c5ae1-b072-11ea-91be-0050568b5c63"}
        )
        self.assertTrue(offline[0].supported)

        # 2. Проба вернула пустой список площадок -> supported=False (фитнес без аренды)
        empty_session = MagicMock()
        empty_session.post.return_value = _mock_response(
            json_data={"error": False, "page_data": {"rental_rooms": []}}
        )
        detected_empty = detect_schedule_sources_from_html(
            html_v2_v4,
            page_url="https://olimpikstar.ru/newschedule",
            fetch_linked_widgets=True,
            session=empty_session,
        )
        self.assertEqual(len(detected_empty), 1)
        self.assertFalse(detected_empty[0].supported)
        self.assertIn("без раздела аренды", detected_empty[0].note)

        # 3. Проба вернула неактивную организацию -> supported=False
        inactive_session = MagicMock()
        inactive_session.post.return_value = _mock_response(
            json_data={"error": True, "mess": "1C: Организация не активна"}
        )
        detected_inactive = detect_schedule_sources_from_html(
            '<script src="https://reservi.ru/widget-fit1c.v2/js/config.js" '
            'data-fit-salon-id="f647d2f1-c710-4538-94e3-44e655c08659"></script>',
            page_url="https://salutgeraklion.ru/sektsii/item/94",
            fetch_linked_widgets=True,
            session=inactive_session,
        )
        self.assertEqual(len(detected_inactive), 1)
        self.assertFalse(detected_inactive[0].supported)
        self.assertIn("Организация не активна", detected_inactive[0].note)

    def test_detects_fitness1c_url_and_lundapadel_widget(self) -> None:
        html = """
        <a href="https://www.fitness1c.ru/club/da4f46db-b3d8-4ad8-b9de-d82e78c0b9a1?club_id=c2a84449-d62e-11e9-84ad-b8819891b422">
          Записаться
        </a>
        <script>
          window['params_5a3b8f2e-d47c-41e6-9f2a-7b8d34e1c0a9'] = {
            sportTypes: "PADEL",
            preferredClubs: ["664b1af9-3b28-4844-99ab-940a74148a6a"]
          };
        </script>
        <script src="https://app.lundapadel.ru/booking-widget.js"></script>
        """
        detected = detect_schedule_sources_from_html(
            html,
            page_url="https://example.ru/",
            fetch_linked_widgets=False,
        )
        by_key = {(d.provider, d.external_id): d for d in detected}
        self.assertIn(
            (CourtScheduleProvider.RESERVI, "da4f46db-b3d8-4ad8-b9de-d82e78c0b9a1"),
            by_key,
        )
        self.assertEqual(
            by_key[
                (CourtScheduleProvider.RESERVI, "da4f46db-b3d8-4ad8-b9de-d82e78c0b9a1")
            ].config,
            {"club_id": "c2a84449-d62e-11e9-84ad-b8819891b422"},
        )
        self.assertIn(
            (CourtScheduleProvider.LUNDAPADEL, "664b1af9-3b28-4844-99ab-940a74148a6a"),
            by_key,
        )
        self.assertEqual(
            by_key[
                (
                    CourtScheduleProvider.LUNDAPADEL,
                    "664b1af9-3b28-4844-99ab-940a74148a6a",
                )
            ].config,
            {"sport_type": "PADEL"},
        )

    def test_detect_for_url_follows_booking_subpage(self) -> None:
        main_resp = _mock_response(
            text='<html><body><a href="/about">О клубе</a><a href="/rent">Аренда кортов</a></body></html>'
        )
        main_resp.url = "https://club.example.ru/"
        sub_resp = _mock_response(
            text='<html><body><script src="https://w989354.yclients.com/widgetJS"></script></body></html>'
        )
        sub_resp.url = "https://club.example.ru/rent"

        session = MagicMock()
        session.headers = {}
        session.get.side_effect = [main_resp, sub_resp]

        detected = detect_schedule_sources_for_url(
            "https://club.example.ru/",
            session=session,
        )
        self.assertEqual(len(detected), 1)
        self.assertEqual(detected[0].provider, CourtScheduleProvider.YCLIENTS)
        self.assertEqual(detected[0].external_id, "989354")
        self.assertEqual(session.get.call_count, 2)

    def test_detects_reservi_dynamic_js_set_attribute_and_ignores_comments(
        self,
    ) -> None:
        html = """
        <script>
        (function() {
            var script = document.createElement('script');
            script.src = 'https://reservi.ru/widget-fit1c.v4/script';
            // script.setAttribute('data-fit-apikey', '11111111-1111-1111-1111-111111111111');
            script.setAttribute('data-fit-apikey', 'b137fb54-9705-4a88-8738-f1422ad91289');
            script.setAttribute(
                'data-settings',
                '{"url_data":{"club_id":"f1c7788a-557e-11f0-910a-00505683cb0f","type":"rent"}}'
            );
            document.body.appendChild(script);
        })();
        </script>
        """
        session = MagicMock()
        session.post.return_value = _mock_response(
            json_data={
                "page_data": {
                    "rental_rooms": {
                        "r1": {"title": "Корт 1"},
                        "r2": {"title": "Падел-корт 1"},
                    }
                }
            }
        )
        detected = detect_schedule_sources_from_html(
            html,
            page_url="https://dasport.pro/",
            fetch_linked_widgets=True,
            session=session,
        )
        self.assertEqual(len(detected), 1)
        self.assertEqual(detected[0].provider, CourtScheduleProvider.RESERVI)
        self.assertEqual(
            detected[0].external_id, "b137fb54-9705-4a88-8738-f1422ad91289"
        )
        self.assertEqual(
            detected[0].config,
            {"club_id": "f1c7788a-557e-11f0-910a-00505683cb0f"},
        )
        self.assertTrue(detected[0].supported)

    def test_reservi_probe_filters_non_tennis_halls_and_sets_exclude_keywords(
        self,
    ) -> None:
        count, exclude_kw = infer_non_tennis_exclude_keywords(
            [
                "Корт №1",
                "Корт №2",
                "Зал бадминтона",
                "Зал настольного тенниса",
                "Зал единоборств №1",
                "Фитнес зал №1",
                "Комната для праздников",
            ]
        )
        self.assertEqual(count, 2)
        self.assertEqual(
            exclude_kw,
            ["бадминтон", "настольн", "единоборств", "фитнес", "праздник"],
        )

        session = MagicMock()
        session.post.return_value = _mock_response(
            json_data={
                "page_data": {
                    "rental_rooms": {
                        "1": {"title": "Корт №1"},
                        "2": {"title": "Зал бадминтона"},
                        "3": {"title": "Зал настольного тенниса"},
                        "4": {"title": "Фитнес зал №1"},
                    }
                }
            }
        )
        detected = detect_schedule_sources_from_html(
            '<script src="https://reservi.ru/widget-fit1c.v4/script" '
            'data-fit-apikey="6b2bd03b-7620-4733-a713-c6c31e8deaca"></script>',
            page_url="https://alexclub.ru/lichnij-kabinet.html",
            fetch_linked_widgets=True,
            session=session,
        )
        self.assertEqual(len(detected), 1)
        self.assertTrue(detected[0].supported)
        self.assertEqual(
            detected[0].config.get("exclude_keywords"),
            ["бадминтон", "настольн", "фитнес"],
        )
        self.assertIn("кортов: 1 из 4", detected[0].note)

        # Если среди всех rental_rooms только нетеннисные залы — виджет помечается неподдерживаемым.
        only_fitness_session = MagicMock()
        only_fitness_session.post.return_value = _mock_response(
            json_data={
                "page_data": {
                    "rental_rooms": {
                        "1": {"title": "Фитнес зал №1"},
                        "2": {"title": "Зал единоборств"},
                    }
                }
            }
        )
        detected_non_tennis = detect_schedule_sources_from_html(
            '<script src="https://reservi.ru/widget-fit1c.v4/script" '
            'data-fit-apikey="6b2bd03b-7620-4733-a713-c6c31e8deaca"></script>',
            page_url="https://fitness.example.ru/lk",
            fetch_linked_widgets=True,
            session=only_fitness_session,
        )
        self.assertEqual(len(detected_non_tennis), 1)
        self.assertFalse(detected_non_tennis[0].supported)

    def test_subpage_ranking_prioritizes_lk_and_tennis_over_non_tennis_sports(
        self,
    ) -> None:
        html = """
        <html><body>
          <a href="/arenda-zala-futbola.html">Аренда зала футбола</a>
          <a href="/arenda-zala-volejbola.html">Аренда зала волейбола</a>
          <a href="/arenda-zala-nastolnogo-tennisa.html">Аренда зала настольного тенниса</a>
          <a href="/arenda-zala-badmintona.html">Аренда зала бадминтона</a>
          <a href="/bronirovanie/zabronirovat-tennisnij-kort">Забронировать теннисный корт</a>
          <a href="/lichnij-kabinet.html">Личный кабинет</a>
        </body></html>
        """
        urls = _find_booking_subpage_urls(html, "https://alexclub.ru/", max_links=3)
        self.assertEqual(
            urls[:2],
            [
                "https://alexclub.ru/bronirovanie/zabronirovat-tennisnij-kort",
                "https://alexclub.ru/lichnij-kabinet.html",
            ],
        )

    def test_detects_go2sport_iframe_active_and_inactive(self) -> None:
        iframe_html = '<iframe src="https://go2sport.ru/clubs/padel-pro/?i=1"></iframe>'
        active_session = MagicMock()
        active_session.get.side_effect = [
            _mock_response(
                text='<div id="club-block" data-id="24095" data-stype="0"></div>'
            ),
            _mock_response(
                json_data={
                    "type": "ok",
                    "data": {
                        "places": [
                            {"id": 1947, "name": "Корт №1", "sale_type": "rent_place"},
                            {"id": 1948, "name": "Корт №2", "sale_type": "rent_place"},
                        ]
                    },
                }
            ),
        ]
        detected_active = detect_schedule_sources_from_html(
            iframe_html,
            page_url="https://padelpro.example.ru/book",
            fetch_linked_widgets=True,
            session=active_session,
        )
        self.assertEqual(len(detected_active), 1)
        self.assertEqual(detected_active[0].provider, CourtScheduleProvider.GO2SPORT)
        self.assertEqual(detected_active[0].external_id, "24095")
        self.assertTrue(detected_active[0].supported)
        self.assertEqual(detected_active[0].config, {"club_slug": "padel-pro"})
        self.assertIn("площадок: 2", detected_active[0].note)

        inactive_session = MagicMock()
        inactive_session.get.side_effect = [
            _mock_response(
                text='<div id="club-block" data-id="5" data-stype="0"></div>'
            ),
            _mock_response(json_data={"type": "ok", "data": {"places": []}}),
            _mock_response(json_data={"type": "ok", "data": {"places": []}}),
        ]
        detected_inactive = detect_schedule_sources_from_html(
            '<iframe src="https://go2sport.ru/clubs/dinamit-tennis/?i=1"></iframe>',
            page_url="https://dynamitsport.ru/bronirovanie/zabronirovat-tennisnij-kort",
            fetch_linked_widgets=True,
            session=inactive_session,
        )
        self.assertEqual(len(detected_inactive), 1)
        self.assertEqual(detected_inactive[0].provider, CourtScheduleProvider.GO2SPORT)
        self.assertEqual(detected_inactive[0].external_id, "5")
        self.assertFalse(detected_inactive[0].supported)
        self.assertIn("отключено", detected_inactive[0].note)


class LundaPadelProviderTestCase(SimpleTestCase):
    """Тесты провайдера LundaPadel (app.lundapadel.ru/api/booking2/*)."""

    def test_provider_is_registered_and_signs_headers(self) -> None:
        provider = get_provider(CourtScheduleProvider.LUNDAPADEL)
        self.assertIsInstance(provider, LundaPadelProvider)
        headers = _build_lunda_headers("Thu, 17 Dec 2026 08:00:00 GMT")
        self.assertEqual(headers["X-Date"], "Thu, 17 Dec 2026 08:00:00 GMT")
        self.assertEqual(len(headers["X-Api-Token"]), 64)

    def test_fetches_slots_and_probes_prices(self) -> None:
        day = date(2026, 12, 18)
        club_uid = "c731da55-110d-44ff-80b1-1f16f1ebfe79"
        session = MagicMock()
        session.post.side_effect = [
            # 1. form-config
            _mock_response(
                json_data={
                    "result": {
                        "minDuration": 60,
                        "sportTypes": {"TENNIS": "Теннис"},
                        "courtClosureTypes": {"INDOOR": "В помещении"},
                    }
                }
            ),
            # 2. available-dates
            _mock_response(
                json_data={
                    "result": {
                        "dates": [
                            {
                                "date": "2026-12-18",
                                "durations": [{"duration": 60, "clubUids": [club_uid]}],
                            }
                        ]
                    }
                }
            ),
            # 3. available-slots (08:00, 08:30, 09:00 -> шаг 30, 120 мин от 08:00)
            _mock_response(
                json_data={
                    "result": {
                        "clubSlots": [
                            {
                                "slotGroups": [
                                    {
                                        "slots": [
                                            {
                                                "slot": "2026-12-18T08:00:00",
                                                "past": False,
                                            },
                                            {
                                                "slot": "2026-12-18T08:30:00",
                                                "past": False,
                                            },
                                            {
                                                "slot": "2026-12-18T09:00:00",
                                                "past": False,
                                            },
                                            {
                                                "slot": "2026-12-18T07:00:00",
                                                "past": True,
                                            },
                                        ]
                                    }
                                ]
                            }
                        ]
                    }
                }
            ),
            # 4. offers probe 08:00
            _mock_response(
                json_data={
                    "result": {
                        "oneCourtOffers": [
                            {
                                "price": 2900,
                                "categories": [
                                    {
                                        "categoryName": "Крытые одиночные корты",
                                        "courtClosureType": "INDOOR",
                                    }
                                ],
                            }
                        ]
                    }
                }
            ),
            # 5. offers probe 08:30
            _mock_response(
                json_data={
                    "result": {
                        "oneCourtOffers": [
                            {
                                "price": 3100,
                                "categories": [
                                    {
                                        "categoryName": "Крытые одиночные корты",
                                        "courtClosureType": "INDOOR",
                                    }
                                ],
                            }
                        ]
                    }
                }
            ),
            # 6. offers probe 09:00
            _mock_response(
                json_data={
                    "result": {
                        "oneCourtOffers": [
                            {
                                "price": 3500,
                                "categories": [
                                    {
                                        "categoryName": "Крытые одиночные корты",
                                        "courtClosureType": "INDOOR",
                                    }
                                ],
                            }
                        ]
                    }
                }
            ),
        ]

        source = SimpleNamespace(
            external_id=club_uid,
            config={"sport_type": "TENNIS"},
            booking_url="",
            court=SimpleNamespace(
                website="https://lundatennis.ru/", venue_sport="tennis"
            ),
        )
        slots = LundaPadelProvider().fetch_slots(source, day, day, session=session)
        self.assertEqual(len(slots), 3)
        self.assertEqual(
            [
                (
                    s.start_minute,
                    s.max_duration_minutes,
                    s.price,
                    s.is_indoor,
                    s.court_label,
                )
                for s in slots
            ],
            [
                (480, 120, Decimal("2900.00"), True, "Крытые одиночные корты"),
                (510, 90, Decimal("3100.00"), True, "Крытые одиночные корты"),
                (540, 60, Decimal("3500.00"), True, "Крытые одиночные корты"),
            ],
        )


class Go2SportProviderTestCase(SimpleTestCase):
    """Тесты провайдера Go2Sport (go2sport.ru/clubs/courts-prices/)."""

    def test_provider_is_registered_and_extracts_club_id(self) -> None:
        provider = get_provider(CourtScheduleProvider.GO2SPORT)
        self.assertIsInstance(provider, Go2SportProvider)
        self.assertEqual(
            extract_go2sport_club_id(
                '<div class="b-block" id="club-block" data-id="24095" data-stype="2">'
            ),
            ("24095", 2),
        )
        self.assertIsNone(extract_go2sport_club_id("<div>no club block</div>"))

    def test_fetches_slots_with_pricing_bookings_offers_and_filters(self) -> None:
        # 2026-12-20 — воскресенье (date_w = 0 в JS/Go2Sport)
        day = date(2026, 12, 20)
        session = MagicMock()
        session.get.return_value = _mock_response(
            json_data={
                "type": "ok",
                "data": {
                    "date_w": 0,
                    "schedule": {"from": 32400, "to": 43200},  # 09:00..12:00
                    "places": [
                        {
                            "id": 1947,
                            "name": "Корт ББР №1",
                            "interval": 30,
                            "sale_type": "rent_place",
                            "min_price": "3000",
                            "prices": [
                                {
                                    "days_type": "0",  # будни — не должно сработать в Вс
                                    "dt_from": 0,
                                    "dt_to": 0,
                                    "time_from": 32400,
                                    "time_to": 43200,
                                    "price": "2500",
                                    "is_active": "true",
                                },
                                {
                                    "days_type": "2",  # воскресенье
                                    "dt_from": 1757883600,
                                    "dt_to": 1820955600,
                                    "time_from": 32400,
                                    "time_to": 43200,
                                    "price": "4000",
                                    "is_active": "true",
                                },
                                {
                                    "days_type": "2",
                                    "dt_from": 1757883600,
                                    "dt_to": 1820955600,
                                    "time_from": 41400,  # 11:30 отключено
                                    "time_to": 43200,
                                    "price": "4000",
                                    "is_active": "false",
                                },
                            ],
                        },
                        {
                            "id": 1948,
                            "name": "Групповой билет",
                            "interval": 60,
                            "sale_type": "seance",
                            "prices": [],
                        },
                        {
                            "id": 1949,
                            "name": "Зал бадминтона",
                            "interval": 60,
                            "sale_type": "rent_place",
                            "prices": [
                                {
                                    "days_type": "5",
                                    "dt_from": 0,
                                    "dt_to": 0,
                                    "time_from": 32400,
                                    "time_to": 43200,
                                    "price": "1500",
                                    "is_active": "true",
                                }
                            ],
                        },
                    ],
                    "book": [
                        # 10:00..10:30 занято бронью
                        {"court_id": 1947, "time_from": 36000, "time_to": 37800},
                    ],
                    "group_trainings": [
                        # 11:00..11:30 занято групповой тренировкой -> 10:30 остаётся 30 мин (< min 60)
                        {"court_id": 1947, "time_from": 39600, "time_to": 41400},
                    ],
                    "sale_price_offers": [
                        {
                            "court_ids": ["1947"],
                            "time_from": 32400,
                            "time_to": 34200,  # скидка 10% на 09:00..09:30 -> 3600
                            "sale": 10,
                            "is_percent": True,
                        }
                    ],
                },
            }
        )

        source = SimpleNamespace(
            external_id="24095",
            config={"exclude_keywords": ["бадминтон"]},
            booking_url="https://go2sport.ru/clubs/padel-pro/",
            court=SimpleNamespace(website="https://go2sport.ru/clubs/padel-pro/"),
        )
        slots = Go2SportProvider().fetch_slots(source, day, day, session=session)
        # Свободны только 09:00 (3600) и 09:30 (4000) непрерывным блоком 60 мин.
        # От 09:30 доступно только 30 мин (< 60), поэтому попадает только старт 09:00.
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0].court_label, "Корт ББР №1")
        self.assertEqual(slots[0].start_minute, 540)
        self.assertEqual(slots[0].duration_minutes, 30)
        self.assertEqual(slots[0].max_duration_minutes, 60)
        self.assertEqual(slots[0].price, Decimal("3600.00"))

    def test_resolves_club_id_from_slug_when_external_id_is_not_numeric(self) -> None:
        day = date(2026, 12, 20)
        session = MagicMock()
        session.get.side_effect = [
            _mock_response(
                text='<div id="club-block" data-id="24162" data-stype="0"></div>'
            ),
            _mock_response(
                json_data={
                    "type": "ok",
                    "data": {
                        "date_w": 0,
                        "schedule": {"from": 32400, "to": 36000},
                        "places": [
                            {
                                "id": 2369,
                                "name": "Корт 1",
                                "interval": 60,
                                "sale_type": "rent_place",
                                "prices": [
                                    {
                                        "days_type": "5",
                                        "dt_from": 0,
                                        "dt_to": 0,
                                        "time_from": 32400,
                                        "time_to": 36000,
                                        "price": "3500",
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
            ),
        ]
        source = SimpleNamespace(
            external_id="padel-point",
            config={},
            booking_url="https://go2sport.ru/clubs/padel-point/",
            court=SimpleNamespace(website="https://go2sport.ru/clubs/padel-point/"),
        )
        slots = Go2SportProvider().fetch_slots(source, day, day, session=session)
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0].price, Decimal("3500.00"))
        self.assertEqual(session.get.call_count, 2)


class S3BookingProviderTestCase(SimpleTestCase):
    """Тесты провайдера S3 Booking (bookingApp / dynamic/command, maks-arena.ru)."""

    BOOKING_HTML = """
    <html><body>
      <div class="bookingApp">
        <div class="bookingApp__body bookingApp__track">
          <li data-service-id="4943316" data-service-price="2500">
            <div class="service_info"><span class="title"> Падел-Теннис </span></div>
          </li>
          <li data-service-id="19214916" data-service-price="1800">
            <div class="service_info"><span class="title"> Падел-Теннис сингл </span></div>
          </li>
          <li data-service-id="4515716" data-service-price="">
            <div class="service_info"><span class="title"> Теннис Зал 2 </span></div>
          </li>
          <li data-service-id="4515316" data-service-price="1000">
            <div class="service_info"><span class="title"> Бадминтон Корт 1 </span></div>
          </li>
          <li data-service-id="4943516" data-service-price="800">
            <div class="service_info"><span class="title"> Настольный теннис </span></div>
          </li>
          <li data-service-id="19214316" data-service-price="">
            <div class="service_info"><span class="title"> Волейбол </span></div>
          </li>
        </div>
      </div>
      <script src="/t/v2172/images/booking_assets/js/booking_extra.js"></script>
      <script>$ite.start({"sid":8433983,"vid":8517616,"aid":5594415});</script>
    </body></html>
    """

    TIME_TABLE_HTML = """
    <div class="time-select__header"><p class="title">Свободное время</p></div>
    <ul class="time-select__list book-list">
      <li data-time="07:00" onclick=check_book("07:00") data-standart-price="1250" data-pass-price="1250"> 07:00 - 07:30</li>
      <li data-time="07:30" onclick=check_book("07:30") data-standart-price="1250" data-pass-price="1250"> 07:30 - 08:00</li>
      <li class="disabled" >08:00 - 08:30 </li>
      <li data-time="10:00" onclick=check_book("10:00") data-standart-price="1500" data-pass-price="1250"> 10:00 - 10:30</li>
    </ul>
    """

    def test_extracts_services_site_id_and_filters_court_services(self) -> None:
        services = extract_s3booking_services(self.BOOKING_HTML)
        self.assertEqual(
            services,
            {
                "4943316": "Падел-Теннис",
                "19214916": "Падел-Теннис сингл",
                "4515716": "Теннис Зал 2",
                "4515316": "Бадминтон Корт 1",
                "4943516": "Настольный теннис",
                "19214316": "Волейбол",
            },
        )
        self.assertEqual(extract_s3booking_site_id(self.BOOKING_HTML), "8517616")
        self.assertTrue(is_s3booking_court_service("Падел-Теннис"))
        self.assertTrue(is_s3booking_court_service("Теннис Зал 1"))
        self.assertFalse(is_s3booking_court_service("Бадминтон Корт 1"))
        self.assertFalse(is_s3booking_court_service("Настольный теннис"))
        self.assertFalse(is_s3booking_court_service("Волейбол"))
        self.assertEqual(s3booking_service_sport("Падел-Теннис"), "padel")
        self.assertEqual(s3booking_service_sport("Падел-Теннис сингл"), "padel")
        self.assertEqual(s3booking_service_sport("Теннис Зал 1"), "tennis")
        self.assertEqual(s3booking_service_sport("Настольный теннис"), "")
        self.assertEqual(s3booking_service_sport("Волейбол"), "")

    def test_detects_s3booking_from_booking_page(self) -> None:
        detected = detect_schedule_sources_from_html(
            self.BOOKING_HTML,
            page_url="https://maks-arena.ru/bronirovanie?room=4461116",
            fetch_linked_widgets=False,
        )
        self.assertEqual(len(detected), 1)
        item = detected[0]
        self.assertEqual(item.provider, CourtScheduleProvider.S3BOOKING)
        self.assertEqual(item.external_id, "8517616")
        self.assertTrue(item.supported)
        self.assertEqual(item.booking_url, "https://maks-arena.ru/bronirovanie")
        self.assertEqual(item.config["service_ids"], ["4943316", "19214916", "4515716"])
        self.assertEqual(
            item.config["service_labels"],
            {
                "4943316": "Падел-Теннис",
                "19214916": "Падел-Теннис сингл",
                "4515716": "Теннис Зал 2",
            },
        )
        self.assertEqual(item.config["origin"], "https://maks-arena.ru")

    def test_parses_time_table_and_fetches_slots(self) -> None:
        parsed = parse_s3booking_time_table(self.TIME_TABLE_HTML)
        self.assertEqual(
            [(s.start_minute, s.duration_minutes, s.slot_price) for s in parsed],
            [
                (420, 30, Decimal("1250.00")),
                (450, 30, Decimal("1250.00")),
                (600, 30, Decimal("1500.00")),
            ],
        )

        day = date(2026, 12, 24)
        session = MagicMock()
        session.post.return_value = _mock_response(
            json_data={
                "result": {
                    "data": {
                        "msg": "",
                        "data": {"data": ("<!-- dump -->" + self.TIME_TABLE_HTML)},
                    }
                }
            }
        )
        source = SimpleNamespace(
            external_id="8517616",
            config={
                "origin": "https://maks-arena.ru",
                "booking_path": "/bronirovanie",
                "service_ids": ["4943316"],
                "service_labels": {"4943316": "Падел-Теннис"},
                "min_booking_minutes": 60,
            },
            booking_url="https://maks-arena.ru/bronirovanie",
            court=SimpleNamespace(
                website="https://maks-arena.ru/",
                venue_sport="padel",
            ),
        )
        slots = S3BookingProvider().fetch_slots(source, day, day, session=session)
        # Доступен непрерывный блок 07:00–08:00 (60 мин) и одиночный слот 10:00 (30 мин, < 60).
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0].start_minute, 420)
        self.assertEqual(slots[0].duration_minutes, 30)
        self.assertEqual(slots[0].max_duration_minutes, 60)
        self.assertEqual(slots[0].court_label, "Падел-Теннис")
        self.assertEqual(slots[0].price, Decimal("2500.00"))
        call = session.post.call_args
        self.assertEqual(
            call.args[0],
            "https://maks-arena.ru/-/x-api/v1/public/?method=dynamic/command",
        )
        self.assertEqual(call.kwargs["data"]["alias"], "dt_time_table")
        self.assertEqual(call.kwargs["data"]["data[params][dt_services]"], "4943316")
        self.assertEqual(call.kwargs["headers"]["X-Requested-With"], "XMLHttpRequest")

    def test_filters_services_by_court_venue_sport_and_defaults_min_30_minutes(
        self,
    ) -> None:
        day = date(2026, 12, 24)
        session = MagicMock()
        session.post.return_value = _mock_response(
            json_data={
                "result": {
                    "data": {
                        "msg": "",
                        "data": {"data": self.TIME_TABLE_HTML},
                    }
                }
            }
        )
        source = SimpleNamespace(
            external_id="8517616",
            config={
                "origin": "https://maks-arena.ru",
                "booking_path": "/bronirovanie",
                "service_ids": ["4943316", "4515716"],
                "service_labels": {
                    "4943316": "Падел-Теннис",
                    "4515716": "Теннис Зал 2",
                },
            },
            booking_url="https://maks-arena.ru/bronirovanie",
            court=SimpleNamespace(
                website="https://maks-arena.ru/",
                venue_sport="tennis",
            ),
        )
        slots = S3BookingProvider().fetch_slots(source, day, day, session=session)
        self.assertEqual(session.post.call_count, 1)
        self.assertEqual(
            session.post.call_args.kwargs["data"]["data[params][dt_services]"],
            "4515716",
        )
        self.assertEqual([s.start_minute for s in slots], [420, 450, 600])
        self.assertEqual([s.max_duration_minutes for s in slots], [60, 30, 30])
        self.assertTrue(all(s.court_label == "Теннис Зал 2" for s in slots))
        self.assertEqual(slots[0].price, Decimal("2500.00"))
        self.assertEqual(slots[2].price, Decimal("3000.00"))

    def test_explicit_service_ids_respect_exclude_keywords(self) -> None:
        day = date(2026, 12, 24)
        session = MagicMock()
        session.post.return_value = _mock_response(
            json_data={
                "result": {
                    "data": {
                        "msg": "",
                        "data": {"data": self.TIME_TABLE_HTML},
                    }
                }
            }
        )
        source = SimpleNamespace(
            external_id="8517616",
            config={
                "origin": "https://maks-arena.ru",
                "booking_path": "/bronirovanie",
                "service_ids": ["4943316", "4515716"],
                "service_labels": {
                    "4943316": "Падел-Теннис",
                    "4515716": "Теннис Зал 2",
                },
                "exclude_keywords": ["падел"],
                "min_booking_minutes": 60,
            },
            booking_url="https://maks-arena.ru/bronirovanie",
            court=SimpleNamespace(
                website="https://maks-arena.ru/",
                venue_sport="both",
            ),
        )
        slots = S3BookingProvider().fetch_slots(source, day, day, session=session)
        self.assertEqual(session.post.call_count, 1)
        self.assertEqual(
            session.post.call_args.kwargs["data"]["data[params][dt_services]"],
            "4515716",
        )
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0].court_label, "Теннис Зал 2")

    def test_provider_registered(self) -> None:
        provider = get_provider(CourtScheduleProvider.S3BOOKING)
        self.assertIsInstance(provider, S3BookingProvider)
