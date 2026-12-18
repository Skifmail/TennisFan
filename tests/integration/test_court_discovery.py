"""Интеграционные и модульные тесты автопоиска кортов и клиента GigaChat."""

from __future__ import annotations

import io
import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from lxml import html as lxml_html
from PIL import Image

from apps.core.gigachat import GigaChatClient, extract_json_object
from apps.core.sports import VenueSport
from apps.courts.discovery.base import (
    DiscoveredOrg,
    OrgSearchStats,
    is_relevant_org,
    merge_photo_candidates,
)
from apps.courts.discovery.base import (
    strip_city_prefix_from_address as _strip_city_prefix_from_address,
)
from apps.courts.discovery.llm_enricher import (
    build_directory_description,
    enrich_court_with_gigachat,
)
from apps.courts.discovery.pipeline import (
    execute_discovery_run,
    find_duplicate_court,
    get_default_discovery_provider,
    import_candidate_to_court,
)
from apps.courts.discovery.scraper import (
    WebsiteScrapeResult,
    _extract_visible_text,
)
from apps.courts.discovery.twogis_search import (
    TwoGisSearchError,
    _format_twogis_schedule,
    _parse_twogis_item,
    clear_city_id_cache,
    get_twogis_api_key,
    search_organizations_twogis,
)
from apps.courts.discovery.yandex_maps import (
    YandexMapsPlace,
    lookup_yandex_maps_place,
)
from apps.courts.discovery.yandex_search import (
    YandexOrgSearchError,
    _parse_feature,
    get_yandex_search_api_key,
    search_organizations_yandex,
)
from apps.courts.models import (
    Court,
    CourtDiscoveryCandidate,
    CourtDiscoveryCandidateStatus,
    CourtDiscoveryProvider,
    CourtDiscoveryRun,
    CourtDiscoveryRunStatus,
    CourtPhoto,
    CourtScheduleProvider,
    CourtScheduleSource,
)

User = get_user_model()


def _make_jpeg_bytes() -> bytes:
    """Сгенерировать минимальный валидный JPEG в памяти для тестов загрузки фото."""
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=(30, 120, 60)).save(buf, format="JPEG")
    return buf.getvalue()


class GigaChatClientTestCase(TestCase):
    """Тесты OAuth и парсинга JSON клиента GigaChat."""

    def tearDown(self) -> None:
        GigaChatClient.clear_token_cache()

    def test_extract_json_object_from_markdown_fence(self) -> None:
        raw = 'Вот результат:\n```json\n{"description": "Клуб", "courts_count": 4}\n```'
        parsed = extract_json_object(raw)
        self.assertEqual(parsed["description"], "Клуб")
        self.assertEqual(parsed["courts_count"], 4)

    def test_oauth_and_chat_completion_caches_token(self) -> None:
        oauth_resp = MagicMock(status_code=200)
        oauth_resp.json.return_value = {
            "access_token": "tok-123",
            "expires_at": 4_102_444_800_000,
        }
        chat_resp = MagicMock(status_code=200)
        chat_resp.json.return_value = {
            "choices": [{"message": {"content": '{"description": "Отличный клуб"}'}}]
        }

        with patch("apps.core.gigachat.requests.post") as mock_post:
            mock_post.side_effect = [oauth_resp, chat_resp, chat_resp]
            client = GigaChatClient(auth_key="base64-auth", scope="GIGACHAT_API_PERS")
            first = client.chat_json(system_prompt="sys", user_prompt="u1")
            second = client.chat_json(system_prompt="sys", user_prompt="u2")

        self.assertEqual(first["description"], "Отличный клуб")
        self.assertEqual(second["description"], "Отличный клуб")
        # 1 вызов OAuth + 2 вызова chat/completions
        self.assertEqual(mock_post.call_count, 3)

    def test_direct_api_key_skips_oauth(self) -> None:
        chat_resp = MagicMock(status_code=200)
        chat_resp.json.return_value = {
            "choices": [{"message": {"content": '{"description": "Cloud.ru"}'}}]
        }
        with patch(
            "apps.core.gigachat.requests.post", return_value=chat_resp
        ) as mock_post:
            client = GigaChatClient(
                auth_key="",
                api_key="direct-bearer-key",
                api_url="https://foundation-models.api.cloud.ru/v1/chat/completions",
            )
            res = client.chat_json(system_prompt="sys", user_prompt="u1")

        self.assertEqual(res["description"], "Cloud.ru")
        self.assertEqual(mock_post.call_count, 1)
        headers = mock_post.call_args.kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer direct-bearer-key")

    def test_aistudio_defaults_url_normalization_and_rate_limit_retry(self) -> None:
        rate_limited = MagicMock(status_code=429, headers={"Retry-After": "1"})
        ok_resp = MagicMock(status_code=200, headers={})
        ok_resp.json.return_value = {
            "choices": [{"message": {"content": '{"description": "AI Studio"}'}}]
        }

        client = GigaChatClient(auth_key="", api_key="aisk_test_key")
        self.assertEqual(
            client.api_url, "https://api.aistudio.giga.chat/v1/chat/completions"
        )
        self.assertEqual(client.model, "GigaChat-4-37B-A4B")
        self.assertTrue(client.verify)

        short_url_client = GigaChatClient(
            auth_key="",
            api_key="aisk_test_key",
            api_url="https://api.aistudio.giga.chat/v1",
        )
        self.assertEqual(
            short_url_client.api_url,
            "https://api.aistudio.giga.chat/v1/chat/completions",
        )

        with (
            patch(
                "apps.core.gigachat.requests.post",
                side_effect=[rate_limited, ok_resp],
            ) as mock_post,
            patch("apps.core.gigachat.time.sleep") as mock_sleep,
        ):
            res = client.chat_json(system_prompt="sys", user_prompt="u1")

        self.assertEqual(res["description"], "AI Studio")
        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_called_once_with(1.0)


class CourtDiscoveryPipelineTestCase(TestCase):
    """Тесты парсинга Яндекса, обогащения GigaChat, дедупликации и импорта."""

    def test_strip_city_prefix_and_parse_feature(self) -> None:
        self.assertEqual(
            _strip_city_prefix_from_address(
                "Россия, Республика Татарстан, Казань, ул. Оренбургский тракт, 101",
                "Казань",
            ),
            "ул. Оренбургский тракт, 101",
        )
        self.assertEqual(
            _strip_city_prefix_from_address(
                "Россия, Краснодарский край, Сочи",
                "Сочи",
            ),
            "",
        )
        feature = {
            "geometry": {"coordinates": [49.152345, 55.741234]},
            "properties": {
                "CompanyMetaData": {
                    "id": "112233",
                    "name": "Казанская академия тенниса",
                    "address": "Россия, Казань, Оренбургский тракт, 101",
                    "url": "kazantennis.ru",
                    "Phones": [{"formatted": "+7 (843) 221-24-00"}],
                    "Hours": {"text": "ежедневно, 07:00–23:00"},
                    "Categories": [{"name": "Теннисный корт"}],
                }
            },
        }
        org = _parse_feature(feature, default_city="Казань")
        assert org is not None
        self.assertEqual(org.name, "Казанская академия тенниса")
        self.assertEqual(org.address, "Оренбургский тракт, 101")
        self.assertEqual(org.website, "https://kazantennis.ru")
        self.assertEqual(org.latitude, 55.741234)
        self.assertEqual(org.longitude, 49.152345)

        # Настольный теннис должен отсеиваться
        table_tennis = {
            "properties": {
                "CompanyMetaData": {
                    "id": "999",
                    "name": "Клуб настольного тенниса Топспин",
                    "Categories": [{"name": "Настольный теннис"}],
                }
            }
        }
        self.assertIsNone(_parse_feature(table_tennis, default_city="Казань"))

    def test_enrich_court_with_gigachat_parses_fields(self) -> None:
        fake_client = MagicMock(spec=GigaChatClient)
        fake_client.is_configured = True
        fake_client.chat_json.return_value = {
            "description": "Современный теннисный клуб с 6 крытыми кортами хард.",
            "venue_sport": "tennis",
            "courts_count": 6,
            "is_indoor": True,
            "is_outdoor": True,
            "indoor_surfaces": ["hard"],
            "outdoor_surfaces": ["clay"],
            "has_lighting": True,
            "racket_rental": True,
            "has_parking": True,
            "has_training": True,
            "rental_price_min": 2500,
            "rental_price_max": 4200,
            "review_notes": ["Уточнить наличие перетяжки ракеток"],
        }
        enriched = enrich_court_with_gigachat(
            name="Академия",
            city="Казань",
            address="Оренбургский тракт, 101",
            categories=["Теннисный корт"],
            working_hours="07:00–23:00",
            website_title="Академия",
            website_meta="",
            website_text="6 крытых хард кортов, парковка, аренда от 2500 руб.",
            client=fake_client,
        )
        self.assertTrue(enriched.llm_used)
        self.assertEqual(enriched.courts_count, 6)
        self.assertTrue(enriched.is_indoor)
        self.assertEqual(enriched.indoor_surfaces, ["hard"])
        self.assertEqual(enriched.outdoor_surfaces, ["clay"])
        self.assertEqual(enriched.rental_price_min, Decimal("2500.00"))
        self.assertEqual(enriched.rental_price_max, Decimal("4200.00"))

    def test_full_run_duplicate_detection_and_import(self) -> None:
        existing = Court.objects.create(
            name="Уже Есть Корт",
            slug="uzhe-est-kort",
            city="Казань",
            address="ул. Тестовая, 1",
            latitude=Decimal("55.790000"),
            longitude=Decimal("49.120000"),
            is_active=True,
        )
        run = CourtDiscoveryRun.objects.create(
            city="Казань",
            provider=CourtDiscoveryProvider.YANDEX_SEARCH,
            venue_sport=VenueSport.TENNIS,
            max_results=10,
            use_llm=True,
        )

        orgs = [
            DiscoveredOrg(
                external_id="org-dup",
                name="Уже Есть Корт",
                city="Казань",
                address="ул. Тестовая, 1",
                latitude=55.79001,
                longitude=49.12001,
                website="https://dup.example.ru/",
            ),
            DiscoveredOrg(
                external_id="org-new",
                name="Новый Теннисный Клуб",
                city="Казань",
                address="ул. Спортивная, 10",
                latitude=55.81000,
                longitude=49.15000,
                phone="+7 (843) 111-22-33",
                website="https://newclub.example.ru/",
                working_hours="07:00–23:00",
            ),
        ]
        self.assertEqual(find_duplicate_court(orgs[0]), existing)
        self.assertIsNone(find_duplicate_court(orgs[1]))

        scrape_res = WebsiteScrapeResult(
            url="https://newclub.example.ru/",
            title="Новый Теннисный Клуб",
            combined_text="Крытый хард, 4 корта, парковка, аренда 3000 руб/час.",
            whatsapp="+79991112233",
            photo_candidates=[
                {
                    "url": "https://newclub.example.ru/court1.jpg",
                    "alt": "Корт 1",
                    "selected": True,
                    "is_main": True,
                },
                {
                    "url": "https://newclub.example.ru/court2.jpg",
                    "alt": "Корт 2",
                    "selected": True,
                    "is_main": False,
                },
            ],
            detected_schedule_sources=[
                {
                    "provider": CourtScheduleProvider.YCLIENTS,
                    "external_id": "777888",
                    "booking_url": "https://n777888.yclients.com/",
                    "config": {},
                    "supported": True,
                    "note": "YCLIENTS форма",
                }
            ],
            pages_visited=2,
        )

        fake_llm = MagicMock()
        fake_llm.is_configured = True
        fake_llm.chat_json.return_value = {
            "description": "Новый клуб в Казани с 4 крытыми кортами хард и парковкой.",
            "venue_sport": "tennis",
            "courts_count": 4,
            "is_indoor": True,
            "is_outdoor": False,
            "indoor_surfaces": ["hard"],
            "has_parking": True,
            "rental_price_min": 3000,
            "rental_price_max": 3500,
        }

        with (
            patch(
                "apps.courts.discovery.pipeline.search_organizations_yandex",
                return_value=orgs,
            ),
            patch(
                "apps.courts.discovery.pipeline.scrape_club_website",
                return_value=scrape_res,
            ),
            patch(
                "apps.courts.discovery.pipeline.GigaChatClient",
                return_value=fake_llm,
            ),
        ):
            execute_discovery_run(run.pk)

        run.refresh_from_db()
        self.assertEqual(run.status, CourtDiscoveryRunStatus.COMPLETED)
        self.assertEqual(run.created_count, 2)
        self.assertEqual(run.duplicate_count, 1)

        dup_cand = CourtDiscoveryCandidate.objects.get(external_id="org-dup")
        self.assertEqual(dup_cand.status, CourtDiscoveryCandidateStatus.DUPLICATE)
        self.assertEqual(dup_cand.duplicate_of, existing)
        self.assertFalse(dup_cand.llm_used)

        new_cand = CourtDiscoveryCandidate.objects.get(external_id="org-new")
        self.assertEqual(new_cand.status, CourtDiscoveryCandidateStatus.READY)
        self.assertTrue(new_cand.llm_used)
        self.assertEqual(new_cand.courts_count, 4)
        self.assertEqual(fake_llm.chat_json.call_count, 1)

        jpeg_bytes = _make_jpeg_bytes()
        fake_sync_res = MagicMock(ok=True, slots_count=9)
        with (
            patch(
                "apps.courts.discovery.pipeline._download_image_bytes",
                return_value=(jpeg_bytes, "jpg"),
            ),
            patch(
                "apps.courts.discovery.pipeline.sync_all_sources",
                return_value=[fake_sync_res],
            ) as mock_sync,
        ):
            court, photos_saved, slots_synced = import_candidate_to_court(new_cand)

        self.assertEqual(court.name, "Новый Теннисный Клуб")
        self.assertEqual(court.city, "Казань")
        self.assertEqual(photos_saved, 2)
        self.assertTrue(bool(court.image))
        self.assertEqual(CourtPhoto.objects.filter(court=court).count(), 1)
        self.assertEqual(slots_synced, 9)
        mock_sync.assert_called_once_with(court_ids=[court.pk], max_workers=2)
        self.assertTrue(
            CourtScheduleSource.objects.filter(
                court=court,
                provider=CourtScheduleProvider.YCLIENTS,
                external_id="777888",
            ).exists()
        )
        new_cand.refresh_from_db()
        self.assertEqual(new_cand.status, CourtDiscoveryCandidateStatus.IMPORTED)
        self.assertEqual(new_cand.imported_court, court)

    @override_settings(
        YANDEX_SEARCH_API_KEY="",
        YANDEX_GEOCODER_API_KEY="geocoder-only-key",
        YANDEX_MAPS_API_KEY="maps-only-key",
    )
    def test_yandex_search_key_does_not_fallback_to_geocoder_key(self) -> None:
        self.assertEqual(get_yandex_search_api_key(), "")
        with self.assertRaises(YandexOrgSearchError) as ctx:
            search_organizations_yandex(city="Сочи")
        self.assertIn("YANDEX_SEARCH_API_KEY", str(ctx.exception))
        self.assertIn("2ГИС", str(ctx.exception))

    @override_settings(
        YANDEX_SEARCH_API_KEY="search-key",
        YANDEX_GEOCODER_API_KEY="geocoder-key",
        YANDEX_GEOCODER_REFERER="https://tennisfan.ru",
    )
    def test_yandex_search_uses_geocoder_key_for_bbox_and_explains_403(self) -> None:
        resp_403 = MagicMock(
            status_code=403,
            text='{"statusCode":403,"error":"Forbidden","message":"Invalid key"}',
        )
        with (
            patch(
                "apps.courts.discovery.yandex_search._get_city_bbox",
                return_value=((39.72, 43.58), (0.3, 0.3)),
            ) as mock_bbox,
            patch(
                "apps.courts.discovery.yandex_search.requests.get",
                return_value=resp_403,
            ),
        ):
            with self.assertRaises(YandexOrgSearchError) as ctx:
                search_organizations_yandex(city="Сочи")

        mock_bbox.assert_called_once_with(
            "Сочи",
            api_key="geocoder-key",
            referer="https://tennisfan.ru",
        )
        self.assertIn("HTTP 403", str(ctx.exception))
        self.assertIn("API Поиска по организациям", str(ctx.exception))
        self.assertIn("2ГИС", str(ctx.exception))

    def test_twogis_schedule_formatting_and_item_parsing(self) -> None:
        self.assertEqual(_format_twogis_schedule({"is_24x7": True}), "круглосуточно")
        daily_schedule = {
            day: {"working_hours": [{"from": "07:00", "to": "23:00"}]}
            for day in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
        }
        self.assertEqual(
            _format_twogis_schedule(daily_schedule), "ежедневно, 07:00–23:00"
        )
        split_schedule = {
            "Mon": {"working_hours": [{"from": "08:00", "to": "22:00"}]},
            "Tue": {"working_hours": [{"from": "08:00", "to": "22:00"}]},
            "Wed": {"working_hours": [{"from": "08:00", "to": "22:00"}]},
            "Thu": {"working_hours": [{"from": "08:00", "to": "22:00"}]},
            "Fri": {"working_hours": [{"from": "08:00", "to": "22:00"}]},
            "Sat": {"working_hours": [{"from": "09:00", "to": "21:00"}]},
            "Sun": {"working_hours": [{"from": "09:00", "to": "21:00"}]},
        }
        self.assertEqual(
            _format_twogis_schedule(split_schedule),
            "Пн–Пт 08:00–22:00, Сб–Вс 09:00–21:00",
        )

        item = {
            "id": "70000001012345678",
            "type": "branch",
            "name": "Теннисный парк Ривьера, теннисный клуб",
            "name_ex": {
                "primary": "Теннисный парк Ривьера",
                "extension": "теннисный клуб",
            },
            "address_name": "улица Егорова, 1",
            "full_address_name": "Сочи, улица Егорова, 1",
            "point": {"lat": 43.590123, "lon": 39.715432},
            "adm_div": [
                {"id": "1", "name": "Россия", "type": "country"},
                {"id": "2", "name": "Сочи", "type": "city"},
                {"id": "3", "name": "Центральный район", "type": "district"},
            ],
            "rubrics": [{"id": "10", "name": "Теннисные корты", "kind": "primary"}],
            "schedule": daily_schedule,
            "contact_groups": [
                {
                    "contacts": [
                        {
                            "type": "phone",
                            "text": "+7 (862) 264-00-00",
                            "value": "+78622640000",
                        },
                        {
                            "type": "website",
                            "url": "https://vk.com/riviera_tennis",
                        },
                        {
                            "type": "website",
                            "text": "riviera-tennis.ru",
                            "url": "https://riviera-tennis.ru",
                        },
                        {
                            "type": "whatsapp",
                            "url": "https://wa.me/79180001122",
                        },
                    ]
                }
            ],
        }
        org = _parse_twogis_item(item, default_city="Сочи")
        assert org is not None
        self.assertEqual(org.external_source, "2gis")
        self.assertEqual(org.external_id, "70000001012345678")
        self.assertEqual(org.name, "Теннисный парк Ривьера")
        self.assertEqual(org.address, "улица Егорова, 1")
        self.assertEqual(org.district, "Центральный район")
        self.assertEqual(org.latitude, 43.590123)
        self.assertEqual(org.longitude, 39.715432)
        self.assertEqual(org.phone, "+7 (862) 264-00-00")
        self.assertEqual(org.website, "https://riviera-tennis.ru")
        self.assertEqual(org.whatsapp, "+79180001122")
        self.assertEqual(org.working_hours, "ежедневно, 07:00–23:00")
        self.assertEqual(org.raw["url_2gis"], "https://2gis.ru/firm/70000001012345678")

        # Настольный теннис отсеивается и в 2ГИС
        noise_item = {
            "id": "70000001099999999",
            "type": "branch",
            "name": "Пинг-понг клуб",
            "rubrics": [{"name": "Настольный теннис"}],
        }
        self.assertIsNone(_parse_twogis_item(noise_item, default_city="Сочи"))

    @override_settings(TWOGIS_API_KEY="demo-2gis-key")
    def test_search_organizations_twogis_resolves_city_handles_404_and_runs_pipeline(
        self,
    ) -> None:
        clear_city_id_cache()
        self.assertEqual(get_twogis_api_key(), "demo-2gis-key")

        city_resp = MagicMock(status_code=200)
        city_resp.json.return_value = {
            "meta": {"code": 200},
            "result": {
                "total": 1,
                "items": [
                    {
                        "id": "4504222397630999",
                        "name": "Сочи",
                        "type": "adm_div",
                        "subtype": "city",
                    }
                ],
            },
        }
        query1_resp = MagicMock(status_code=200)
        query1_resp.json.return_value = {
            "meta": {"code": 200},
            "result": {
                "total": 1,
                "items": [
                    {
                        "id": "70000001055555555",
                        "type": "branch",
                        "name": "Адлер Арена",
                        "address_name": "улица Ленина, 219",
                        "point": {"lat": 43.465000, "lon": 39.910000},
                        "adm_div": [{"name": "Адлерский район", "type": "district"}],
                        "rubrics": [{"name": "Теннисные корты"}],
                        "contact_groups": [
                            {
                                "contacts": [
                                    {
                                        "type": "phone",
                                        "text": "+7 (918) 555-44-33",
                                    },
                                    {
                                        "type": "whatsapp",
                                        "value": "https://wa.me/79185554433",
                                    },
                                ]
                            }
                        ],
                    }
                ],
            },
        }
        # 2GIS возвращает HTTP 200 + meta.code=404 (itemNotFound), когда результатов нет.
        query2_404_resp = MagicMock(status_code=200)
        query2_404_resp.json.return_value = {
            "meta": {
                "code": 404,
                "error": {"type": "itemNotFound", "message": "Results not found"},
            }
        }

        with patch(
            "apps.courts.discovery.twogis_search.requests.get",
            side_effect=[city_resp, query1_resp, query2_404_resp],
        ) as mock_get:
            orgs = search_organizations_twogis(
                city="Сочи",
                venue_sport=VenueSport.TENNIS,
                max_results=20,
            )

        self.assertEqual(len(orgs), 1)
        self.assertEqual(orgs[0].name, "Адлер Арена")
        self.assertEqual(orgs[0].district, "Адлерский район")
        self.assertEqual(orgs[0].whatsapp, "+79185554433")
        # Проверяем, что во втором запросе передан точный поиск по рубрике теннисных кортов
        # с city_id и page_size=10 (совместимо с демо-ключом).
        second_call_params = mock_get.call_args_list[1].kwargs["params"]
        self.assertEqual(second_call_params["city_id"], "4504222397630999")
        self.assertEqual(second_call_params["rubric_id"], "51241")
        self.assertEqual(second_call_params["page_size"], 10)
        self.assertNotIn("q", second_call_params)

        # Проверим полный запуск pipeline через провайдер 2ГИС
        run = CourtDiscoveryRun.objects.create(
            city="Сочи",
            provider=CourtDiscoveryProvider.TWOGIS,
            venue_sport=VenueSport.TENNIS,
            max_results=10,
            use_llm=False,
        )
        with patch(
            "apps.courts.discovery.pipeline.search_organizations_twogis",
            return_value=orgs,
        ):
            execute_discovery_run(run.pk)

        run.refresh_from_db()
        self.assertEqual(run.status, CourtDiscoveryRunStatus.COMPLETED)
        cand = CourtDiscoveryCandidate.objects.get(run=run)
        self.assertEqual(cand.external_source, CourtDiscoveryProvider.TWOGIS)
        self.assertEqual(cand.district, "Адлерский район")
        self.assertEqual(cand.whatsapp, "+79185554433")

    @override_settings(TWOGIS_API_KEY="demo-2gis-key")
    def test_search_organizations_twogis_handles_demo_page_limit_gracefully(
        self,
    ) -> None:
        clear_city_id_cache()
        city_resp = MagicMock(status_code=200)
        city_resp.json.return_value = {
            "meta": {"code": 200},
            "result": {
                "total": 1,
                "items": [
                    {
                        "id": "4504222397630111",
                        "name": "Королёв",
                        "type": "adm_div",
                        "subtype": "city",
                    }
                ],
            },
        }
        page_responses = [city_resp]
        for page_idx in range(1, 6):
            resp = MagicMock(status_code=200)
            resp.json.return_value = {
                "meta": {"code": 200},
                "result": {
                    "total": 80,
                    "items": [
                        {
                            "id": f"700000010{page_idx}{idx:02d}",
                            "type": "branch",
                            "name": f"Клуб {page_idx}-{idx}",
                            "address_name": f"ул. Тестовая, {page_idx}{idx}",
                            "rubrics": [{"name": "Теннисные корты"}],
                        }
                        for idx in range(10)
                    ],
                },
            }
            page_responses.append(resp)

        # На 6-й странице демо-ключ возвращает 403 — поиск должен мягко завершить запрос,
        # сохранив 50 найденных клубов (без ошибки).
        demo_limit_resp = MagicMock(status_code=403, text="Page limit exceeded")
        demo_limit_resp.json.return_value = {
            "meta": {
                "code": 403,
                "error": {"type": "forbidden", "message": "Demo page limit"},
            }
        }
        page_responses.append(demo_limit_resp)

        # Второй запрос ("теннисный клуб") возвращает 404 itemNotFound.
        empty_resp = MagicMock(status_code=200)
        empty_resp.json.return_value = {"meta": {"code": 404}}
        page_responses.append(empty_resp)

        with patch(
            "apps.courts.discovery.twogis_search.requests.get",
            side_effect=page_responses,
        ) as mock_get:
            # Передаём "Королев" через «е», чтобы заодно проверить нормализацию «ё/е»
            orgs = search_organizations_twogis(
                city="Королев",
                venue_sport=VenueSport.TENNIS,
                max_results=60,
            )

        self.assertEqual(len(orgs), 50)
        self.assertEqual(
            mock_get.call_args_list[1].kwargs["params"]["city_id"],
            "4504222397630111",
        )

    @override_settings(TWOGIS_API_KEY="demo-2gis-key")
    def test_search_organizations_twogis_falls_back_to_text_queries_on_rubric_error(
        self,
    ) -> None:
        clear_city_id_cache()
        city_resp = MagicMock(status_code=200)
        city_resp.json.return_value = {
            "meta": {"code": 200},
            "result": {
                "total": 1,
                "items": [
                    {
                        "id": "4504222397630222",
                        "name": "Сочи",
                        "type": "adm_div",
                        "subtype": "city",
                    }
                ],
            },
        }
        rubric_error_resp = MagicMock(status_code=200)
        rubric_error_resp.json.return_value = {
            "meta": {
                "code": 400,
                "error": {"type": "badRequest", "message": "Unsupported rubric"},
            }
        }
        text_resp = MagicMock(status_code=200)
        text_resp.json.return_value = {
            "meta": {"code": 200},
            "result": {
                "total": 1,
                "items": [
                    {
                        "id": "70000001066666666",
                        "type": "branch",
                        "name": "Клуб Ривьера",
                        "address_name": "улица Егорова, 1",
                        "rubrics": [{"name": "Теннисные корты"}],
                    }
                ],
            },
        }
        with patch(
            "apps.courts.discovery.twogis_search.requests.get",
            side_effect=[city_resp, rubric_error_resp, text_resp],
        ) as mock_get:
            orgs = search_organizations_twogis(
                city="Сочи",
                venue_sport=VenueSport.TENNIS,
                max_results=1,
            )

        self.assertEqual(len(orgs), 1)
        self.assertEqual(orgs[0].name, "Клуб Ривьера")
        rubric_params = mock_get.call_args_list[1].kwargs["params"]
        self.assertEqual(rubric_params["rubric_id"], "51241")
        text_params = mock_get.call_args_list[2].kwargs["params"]
        self.assertEqual(text_params["city_id"], "4504222397630222")
        self.assertEqual(text_params["q"], "теннисный корт")
        self.assertNotIn("rubric_id", text_params)

    @override_settings(TWOGIS_API_KEY="bad-key")
    def test_search_organizations_twogis_raises_on_meta_403(self) -> None:
        clear_city_id_cache()
        resp_403 = MagicMock(status_code=200)
        resp_403.json.return_value = {
            "meta": {
                "code": 403,
                "error": {"type": "authorizationError", "message": "Invalid key"},
            }
        }
        with patch(
            "apps.courts.discovery.twogis_search.requests.get",
            return_value=resp_403,
        ):
            with self.assertRaises(TwoGisSearchError) as ctx:
                search_organizations_twogis(city="Сочи")
        self.assertIn("403", str(ctx.exception))
        self.assertIn("TWOGIS_API_KEY", str(ctx.exception))

    def test_relevance_filter_requires_sport_profile_and_blocks_fitness_noise(
        self,
    ) -> None:
        self.assertFalse(
            is_relevant_org(
                "Zfit",
                ["Фитнес-клубы", "Тренажёрные залы", "Бассейны"],
                venue_sport="tennis",
            )
        )
        self.assertTrue(
            is_relevant_org(
                "Витамин",
                ["Теннисные корты", "Тренажёрные залы", "Бани и сауны"],
                venue_sport="tennis",
            )
        )
        self.assertFalse(
            is_relevant_org(
                "Прайм",
                ["Падел-корты", "Спортивные секции"],
                venue_sport="tennis",
            )
        )
        self.assertTrue(
            is_relevant_org(
                "Прайм",
                ["Падел-корты", "Спортивные секции"],
                venue_sport="padel",
            )
        )
        self.assertTrue(
            is_relevant_org(
                "Прайм",
                ["Падел-корты", "Спортивные секции"],
                venue_sport="both",
            )
        )

        fitness_item = {
            "id": "70000001025132361",
            "type": "branch",
            "name": "Zfit, фитнес-клуб",
            "rubrics": [
                {"name": "Фитнес-клубы"},
                {"name": "Тренажёрные залы"},
                {"name": "Бассейны"},
            ],
        }
        self.assertIsNone(
            _parse_twogis_item(
                fitness_item,
                default_city="Сочи",
                venue_sport="tennis",
            )
        )
        padel_item = {
            "id": "70000001117691949",
            "type": "branch",
            "name": "Прайм",
            "address_name": "Первомайская улица, 29",
            "rubrics": [{"name": "Падел-корты"}, {"name": "Спортивные секции"}],
        }
        self.assertIsNone(
            _parse_twogis_item(
                padel_item,
                default_city="Сочи",
                venue_sport="tennis",
            )
        )
        padel_org = _parse_twogis_item(
            padel_item,
            default_city="Сочи",
            venue_sport="padel",
        )
        assert padel_org is not None
        self.assertEqual(padel_org.name, "Прайм")

    def test_merge_photo_candidates_prefers_site_and_fills_from_fallback(
        self,
    ) -> None:
        primary = [
            {
                "url": "https://club.example/court1.jpg",
                "alt": "Корт 1",
                "selected": True,
                "is_main": True,
            }
        ]
        fallback = [
            {
                "url": f"https://avatars.mds.yandex.net/photo-{idx}/XL",
                "alt": f"Фото {idx}",
                "selected": True,
                "is_main": idx == 0,
            }
            for idx in range(7)
        ]
        merged = merge_photo_candidates(primary, fallback)
        self.assertEqual(merged[0]["url"], "https://club.example/court1.jpg")
        self.assertTrue(merged[0]["is_main"])
        selected = [item for item in merged if item["selected"]]
        self.assertEqual(len(selected), 5)
        self.assertEqual(
            sum(1 for item in selected if item["is_main"]),
            1,
        )

    def test_scraper_excludes_review_blocks_from_visible_text(self) -> None:
        doc = lxml_html.fromstring(
            """
            <html><body>
              <nav>Меню: Каталог Отзывы Фото Контакты</nav>
              <h1>Матчбол</h1>
              <p>Теннисный клуб, Железнодорожная улица, 15.
                 Ежедневно с 07:00 до 23:00.</p>
              <section id="rating" data-name="block-rating">
                <h2>Отзывы</h2>
                <div class="Rating_review__abc" data-name="feedback-item">
                  <div class="Rating_reviewName___mWsW">Илья К.</div>
                  <p>Хорошее состояние покрытия, можно играть в плохую погоду.</p>
                </div>
              </section>
              <div data-testid="reviews-list">
                <p>Удобное расположение рядом с вокзалом.</p>
              </div>
              <footer>Контакты: +7 918 406 16 81</footer>
            </body></html>
            """
        )
        text = _extract_visible_text(doc)
        self.assertIn("Матчбол", text)
        self.assertIn("Железнодорожная улица", text)
        self.assertIn("07:00 до 23:00", text)
        self.assertNotIn("покрытия", text.lower())
        self.assertNotIn("вокзалом", text.lower())
        self.assertNotIn("Илья", text)
        # Навигационная ссылка «Отзывы» остаётся текстом меню, но сам блок отзывов удалён.
        self.assertNotIn("block-rating", text)

    def test_enrich_rejects_review_based_description_and_uses_directory_facts(
        self,
    ) -> None:
        fake_client = MagicMock(spec=GigaChatClient)
        fake_client.is_configured = True
        fake_client.chat_json.return_value = {
            "description": (
                "Теннисный клуб «Матчбол» расположен в Сочи, в жилом районе "
                "Хоста, на Железнодорожной улице, 15. Работает ежедневно с "
                "07:00 до 23:00. В отзывах отмечают хорошее состояние "
                "покрытия и возможность играть в плохую погоду."
            ),
            "venue_sport": "tennis",
            "courts_count": 1,
            "is_outdoor": True,
        }
        enriched = enrich_court_with_gigachat(
            name="Теннисный клуб «Матчбол»",
            city="Сочи",
            address="Железнодорожная улица, 15",
            district="Хостинский район",
            categories=["Теннисные корты"],
            working_hours="ежедневно, 07:00–23:00",
            website_title="Матчбол",
            website_meta="",
            website_text=(
                "Теннисный клуб «Матчбол», Железнодорожная улица, 15. "
                "Отзывы: хорошее состояние покрытия."
            ),
            default_sport="tennis",
            client=fake_client,
        )
        self.assertTrue(enriched.llm_used)
        self.assertIn("Матчбол", enriched.description)
        self.assertIn("Железнодорожная улица, 15", enriched.description)
        self.assertNotIn("отзыв", enriched.description.lower())
        self.assertNotIn("покрытия", enriched.description.lower())
        self.assertTrue(any("отзыв" in note.lower() for note in enriched.review_notes))
        system_prompt = fake_client.chat_json.call_args.kwargs["system_prompt"]
        self.assertIn("игнорируй", system_prompt.lower())
        self.assertIn("отзыв", system_prompt.lower())

    def test_directory_description_ignores_placeholder_address(self) -> None:
        description = build_directory_description(
            name="Теннисный клуб «Матчбол»",
            city="Сочи",
            address="Объект",
            district="Хостинский район",
            categories=["Теннисные корты"],
            working_hours="ежедневно, 07:00–23:00",
            venue_sport="tennis",
        )
        self.assertIn("Матчбол", description)
        self.assertIn("Район: Хостинский район", description)
        self.assertNotIn("Объект", description)

    def test_twogis_placeholder_address_uses_full_address(self) -> None:
        item = {
            "id": "70000001079685467",
            "type": "branch",
            "name": "Матчбол",
            "address_name": "Объект",
            "full_address_name": (
                "Россия, Краснодарский край, Сочи, жилой район Хоста, "
                "Железнодорожная улица, 15"
            ),
            "adm_div": [{"name": "Хостинский район", "type": "district"}],
            "rubrics": [{"name": "Теннисные корты"}],
        }
        org = _parse_twogis_item(item, default_city="Сочи", venue_sport="tennis")
        assert org is not None
        self.assertEqual(
            org.address,
            "жилой район Хоста, Железнодорожная улица, 15",
        )
        self.assertEqual(org.district, "Хостинский район")

        placeholder_only = dict(
            item,
            full_address_name="Россия, Краснодарский край, Сочи, Объект",
        )
        org_placeholder = _parse_twogis_item(
            placeholder_only,
            default_city="Сочи",
            venue_sport="tennis",
        )
        assert org_placeholder is not None
        self.assertEqual(org_placeholder.address, "")
        self.assertEqual(
            org_placeholder.raw["full_address"],
            "Россия, Краснодарский край, Сочи, Объект",
        )

    def test_scraper_does_not_remove_whole_page_if_root_has_review_class(self) -> None:
        doc = lxml_html.fromstring(
            """
            <html><body class="page-with-reviews">
              <h1>Матчбол</h1>
              <p>Железнодорожная улица, 15, ежедневно 07:00–23:00.</p>
              <div class="ReviewsList">
                <p>В отзыве пользователь хвалит покрытие.</p>
              </div>
            </body></html>
            """
        )
        text = _extract_visible_text(doc)
        self.assertIn("Матчбол", text)
        self.assertIn("Железнодорожная улица, 15", text)
        self.assertNotIn("покрытие", text.lower())

    def test_2gis_placeholder_address_is_repaired_from_yandex_maps_with_site(
        self,
    ) -> None:
        run = CourtDiscoveryRun.objects.create(
            city="Сочи",
            provider=CourtDiscoveryProvider.TWOGIS,
            venue_sport=VenueSport.TENNIS,
            max_results=5,
            use_llm=False,
        )
        org = DiscoveredOrg(
            external_id="70000001079685467",
            name="Теннисный клуб «Матчбол»",
            city="Сочи",
            address="Объект",
            full_address="Россия, Краснодарский край, Сочи, Объект",
            district="Хостинский район",
            latitude=43.513271,
            longitude=39.861113,
            website="https://matchbol-zheleznodorozhnaja-ulitsa.clients.site/",
            categories=["Теннисные корты"],
            external_source="2gis",
        )
        yandex_place = YandexMapsPlace(
            matched_name="Матчбол",
            matched_address=(
                "Краснодарский край, Сочи, жилой район Хоста, "
                "Железнодорожная улица, 15"
            ),
            working_hours="ежедневно, 07:00–23:00",
        )
        scrape_res = WebsiteScrapeResult(
            url="https://matchbol-zheleznodorozhnaja-ulitsa.clients.site/",
            title="Матчбол",
            combined_text="Теннисный клуб «Матчбол». Ежедневно с 07:00 до 23:00.",
        )
        with (
            patch(
                "apps.courts.discovery.pipeline.search_organizations_twogis",
                return_value=[org],
            ),
            patch(
                "apps.courts.discovery.pipeline.lookup_yandex_maps_place",
                return_value=yandex_place,
            ) as mock_lookup,
            patch(
                "apps.courts.discovery.pipeline.scrape_club_website",
                return_value=scrape_res,
            ),
        ):
            execute_discovery_run(run.pk)

        mock_lookup.assert_called_once()
        cand = CourtDiscoveryCandidate.objects.get(run=run)
        self.assertEqual(
            cand.address,
            "жилой район Хоста, Железнодорожная улица, 15",
        )
        self.assertEqual(
            cand.website,
            "https://matchbol-zheleznodorozhnaja-ulitsa.clients.site/",
        )
        self.assertEqual(cand.district, "Хостинский район")

    def test_enrich_without_website_text_skips_llm_and_uses_directory_facts(
        self,
    ) -> None:
        fake_client = MagicMock(spec=GigaChatClient)
        fake_client.is_configured = True
        enriched = enrich_court_with_gigachat(
            name="Витамин",
            city="Сочи",
            address="улица Энергетиков, 7Б",
            district="Адлерский район",
            categories=["Теннисные корты", "Тренажёрные залы"],
            working_hours="ежедневно, 08:00–22:00",
            website_title="",
            website_meta="",
            website_text="",
            default_sport="tennis",
            client=fake_client,
        )
        fake_client.chat_json.assert_not_called()
        self.assertFalse(enriched.llm_used)
        self.assertIn("Витамин", enriched.description)
        self.assertIn("Энергетиков", enriched.description)
        self.assertIn("Теннисные корты", enriched.description)
        self.assertNotIn("сайт", enriched.description.lower())
        self.assertFalse(enriched.has_parking)
        self.assertFalse(enriched.racket_rental)
        self.assertEqual(enriched.padel_surfaces, [])
        self.assertEqual(enriched.indoor_surfaces, [])
        self.assertTrue(enriched.review_notes)

    def test_enrich_llm_cannot_contradict_padel_categories(self) -> None:
        fake_client = MagicMock(spec=GigaChatClient)
        fake_client.is_configured = True
        fake_client.chat_json.return_value = {
            "description": "Падел-клуб с кортами под открытым небом и искусственной травой.",
            "venue_sport": "tennis",
            "indoor_surfaces": ["hard"],
            "outdoor_surfaces": ["clay"],
            "padel_surfaces": ["artificial_grass"],
            "is_indoor": True,
            "is_outdoor": False,
        }
        enriched = enrich_court_with_gigachat(
            name="Прайм",
            city="Сочи",
            address="Первомайская улица, 29",
            categories=["Падел-корты", "Спортивные секции"],
            working_hours="",
            website_title="Прайм Падел",
            website_meta="",
            website_text="Падел-корт с искусственной травой, открытый и крытый.",
            default_sport="padel",
            client=fake_client,
        )
        self.assertTrue(enriched.llm_used)
        self.assertEqual(enriched.venue_sport, "padel")
        self.assertEqual(enriched.padel_surfaces, ["artificial_grass"])
        self.assertEqual(enriched.indoor_surfaces, [])
        self.assertEqual(enriched.outdoor_surfaces, [])

    def test_lookup_yandex_maps_place_extracts_contacts_and_photos(self) -> None:
        state = {
            "stack": [
                {
                    "results": {
                        "items": [
                            {
                                "shortTitle": "Golden Tennis Club",
                                "title": "Golden Tennis Club",
                                "fullAddress": "Краснодарский край, Сочи, улица Просвещения, 17",
                                "coordinates": [39.916282, 43.424563],
                                "urls": [
                                    "http://www.goldentennisclub.ru/?utm_source=yandex&yclid=123"
                                ],
                                "phones": [
                                    {
                                        "number": "8 (800) 707-24-48",
                                        "type": "phone",
                                        "value": "+78007072448",
                                    }
                                ],
                                "socialLinks": [
                                    {
                                        "type": "whatsapp",
                                        "href": "https://wa.me/79184192336?text=hello",
                                    }
                                ],
                                "categories": [{"name": "Гостиница"}],
                                "workingTimeText": "ежедневно, круглосуточно",
                                "photos": {
                                    "count": 2,
                                    "items": [
                                        {
                                            "urlTemplate": "https://avatars.mds.yandex.net/get-altay/1/abc/%s",
                                            "alt": "Golden Tennis Club, корт",
                                        }
                                    ],
                                },
                            },
                            {
                                "shortTitle": "Другой клуб",
                                "title": "Другой клуб",
                                "fullAddress": "Краснодарский край, Сочи, улица Ленина, 1",
                                "coordinates": [39.80, 43.50],
                                "urls": ["https://other.example/"],
                            },
                        ]
                    }
                }
            ]
        }
        html = (
            '<html><body><script type="application/json" class="state-view">'
            + json.dumps(state, ensure_ascii=False)
            + "</script></body></html>"
        )
        resp = MagicMock(status_code=200, text=html)
        with patch(
            "apps.courts.discovery.yandex_maps.requests.get",
            return_value=resp,
        ) as mock_get:
            place = lookup_yandex_maps_place(
                name="Golden Tennis Club",
                city="Сочи",
                address="улица Просвещения, 17",
                latitude=43.424402,
                longitude=39.916235,
                venue_sport="tennis",
            )
        assert place is not None
        mock_get.assert_called_once()
        self.assertEqual(place.matched_name, "Golden Tennis Club")
        self.assertEqual(place.website, "http://www.goldentennisclub.ru/")
        self.assertEqual(place.phone, "8 (800) 707-24-48")
        self.assertEqual(place.whatsapp, "+79184192336")
        self.assertEqual(place.working_hours, "ежедневно, круглосуточно")
        self.assertEqual(place.categories, ["Гостиница"])
        self.assertEqual(len(place.photo_candidates), 1)
        photo = place.photo_candidates[0]
        self.assertEqual(
            photo["url"],
            "https://avatars.mds.yandex.net/get-altay/1/abc/XL",
        )
        self.assertTrue(photo["selected"])
        self.assertTrue(photo["is_main"])

    def test_lookup_yandex_maps_place_rejects_unrelated_org(self) -> None:
        state = {
            "stack": [
                {
                    "results": {
                        "items": [
                            {
                                "shortTitle": "Zfit",
                                "title": "Zfit",
                                "fullAddress": "Краснодарский край, Сочи, улица Пирогова, 10",
                                "coordinates": [39.710919, 43.605453],
                                "urls": ["https://zfit-sochi.ru/"],
                            }
                        ]
                    }
                }
            ]
        }
        resp = MagicMock(
            status_code=200,
            text=(
                '<script class="state-view">'
                + json.dumps(state, ensure_ascii=False)
                + "</script>"
            ),
        )
        with patch(
            "apps.courts.discovery.yandex_maps.requests.get",
            return_value=resp,
        ):
            place = lookup_yandex_maps_place(
                name="Golden Tennis Club",
                city="Сочи",
                address="улица Просвещения, 17",
                latitude=43.424402,
                longitude=39.916235,
            )
        self.assertIsNone(place)

    @override_settings(TWOGIS_API_KEY="test-2gis-key")
    def test_2gis_missing_contacts_falls_back_to_yandex_maps_and_photos(
        self,
    ) -> None:
        run = CourtDiscoveryRun.objects.create(
            city="Сочи",
            provider=CourtDiscoveryProvider.TWOGIS,
            venue_sport=VenueSport.TENNIS,
            max_results=5,
            use_llm=False,
        )
        org = DiscoveredOrg(
            external_id="70000001017551872",
            name="Golden Tennis Club",
            city="Сочи",
            address="улица Просвещения, 17",
            district="Адлерский район",
            latitude=43.424402,
            longitude=39.916235,
            categories=["Теннисные корты", "Гостиницы"],
            external_source="2gis",
        )
        yandex_place = YandexMapsPlace(
            website="https://goldentennisclub.ru/",
            phone="8 (800) 707-24-48",
            whatsapp="+79184192336",
            working_hours="ежедневно, круглосуточно",
            categories=["Гостиница"],
            photo_candidates=[
                {
                    "url": "https://avatars.mds.yandex.net/get-altay/1/abc/XL",
                    "alt": "Golden Tennis Club",
                    "selected": True,
                    "is_main": True,
                }
            ],
            matched_name="Golden Tennis Club",
            matched_address="Краснодарский край, Сочи, улица Просвещения, 17",
        )
        scrape_res = WebsiteScrapeResult(
            url="https://goldentennisclub.ru/",
            title="Golden Tennis Club",
            combined_text="Теннисные корты, бронирование.",
        )
        with (
            patch(
                "apps.courts.discovery.pipeline.search_organizations_twogis",
                return_value=[org],
            ),
            patch(
                "apps.courts.discovery.pipeline.lookup_yandex_maps_place",
                return_value=yandex_place,
            ) as mock_lookup,
            patch(
                "apps.courts.discovery.pipeline.scrape_club_website",
                return_value=scrape_res,
            ) as mock_scrape,
        ):
            execute_discovery_run(run.pk)

        mock_lookup.assert_called_once()
        mock_scrape.assert_called_once_with("https://goldentennisclub.ru/")
        cand = CourtDiscoveryCandidate.objects.get(run=run)
        self.assertEqual(cand.website, "https://goldentennisclub.ru/")
        self.assertEqual(cand.phone, "8 (800) 707-24-48")
        self.assertEqual(cand.whatsapp, "+79184192336")
        self.assertEqual(cand.working_hours, "ежедневно, круглосуточно")
        self.assertEqual(
            cand.selected_photo_urls(),
            ["https://avatars.mds.yandex.net/get-altay/1/abc/XL"],
        )
        self.assertEqual(
            cand.raw_source_data["yandex_maps_fallback"]["website"],
            "https://goldentennisclub.ru/",
        )
        self.assertIn("Golden Tennis Club", cand.description)
        self.assertNotIn("на сайте", cand.description.lower())
        self.assertNotIn("на сайте", " ".join(cand.review_notes).lower())

    def test_candidate_without_website_has_no_false_site_notes(self) -> None:
        run = CourtDiscoveryRun.objects.create(
            city="Сочи",
            venue_sport=VenueSport.TENNIS,
        )
        cand = CourtDiscoveryCandidate(
            run=run,
            name="Витамин",
            city="Сочи",
            address="улица Энергетиков, 7Б",
            district="Адлерский район",
            description=build_directory_description(
                name="Витамин",
                city="Сочи",
                address="улица Энергетиков, 7Б",
                district="Адлерский район",
                categories=["Теннисные корты"],
                venue_sport="tennis",
            ),
        )
        cand.refresh_review_state()
        self.assertIn("Витамин", cand.description)
        self.assertNotIn("сайт", cand.description.lower())
        self.assertNotIn("на сайте", " ".join(cand.review_notes).lower())

    @override_settings(TWOGIS_API_KEY="", YANDEX_SEARCH_API_KEY="ya-key")
    def test_default_provider_falls_back_to_yandex_when_only_yandex_configured(
        self,
    ) -> None:
        self.assertEqual(
            get_default_discovery_provider(),
            CourtDiscoveryProvider.YANDEX_SEARCH,
        )

    @override_settings(TWOGIS_API_KEY="commercial-2gis-key")
    def test_search_organizations_twogis_pagination_and_skip_existing(self) -> None:
        clear_city_id_cache()
        city_resp = MagicMock(status_code=200)
        city_resp.json.return_value = {
            "meta": {"code": 200},
            "result": {
                "total": 1,
                "items": [
                    {
                        "id": "4504222397630222",
                        "name": "Казань",
                        "type": "adm_div",
                        "subtype": "city",
                    }
                ],
            },
        }

        def _make_branch(idx: int) -> dict:
            return {
                "id": f"branch-{idx}",
                "type": "branch",
                "name": f"Теннисный клуб #{idx}",
                "address_name": f"ул. Спортивная, {idx}",
                "rubrics": [{"name": "Теннисные корты"}],
                "point": {"lat": 55.79 + idx * 0.001, "lon": 49.12},
            }

        page2_resp = MagicMock(status_code=200)
        page2_resp.json.return_value = {
            "meta": {"code": 200},
            "result": {
                "total": 35,
                "items": [_make_branch(i) for i in range(11, 21)],
            },
        }
        page3_resp = MagicMock(status_code=200)
        page3_resp.json.return_value = {
            "meta": {"code": 200},
            "result": {
                "total": 35,
                "items": [_make_branch(i) for i in range(21, 31)],
            },
        }

        existing_ids = {f"branch-{i}" for i in range(11, 18)}
        stats = OrgSearchStats()
        with patch(
            "apps.courts.discovery.twogis_search.requests.get",
            side_effect=[city_resp, page2_resp, page3_resp],
        ) as mock_get:
            orgs = search_organizations_twogis(
                city="Казань",
                venue_sport="tennis",
                max_results=5,
                start_page=2,
                skip_predicate=lambda org: org.external_id in existing_ids,
                stats=stats,
            )

        self.assertEqual(len(orgs), 5)
        self.assertEqual(
            [o.external_id for o in orgs],
            ["branch-18", "branch-19", "branch-20", "branch-21", "branch-22"],
        )
        # Первый запрос после резолва города должен начинаться со стр. 2.
        self.assertEqual(mock_get.call_args_list[1].kwargs["params"]["page"], 2)
        self.assertEqual(mock_get.call_args_list[2].kwargs["params"]["page"], 3)
        self.assertEqual(stats.start_page, 2)
        self.assertEqual(stats.last_page, 3)
        self.assertEqual(stats.pages_fetched, 2)
        self.assertEqual(stats.skipped_existing, 7)
        self.assertTrue(stats.has_more)
        # Стр. 3 дочитана частично (взяли 2 из 10) — продолжать следует со стр. 3,
        # чтобы при skip_existing не потерять оставшиеся 8 позиций страницы.
        self.assertEqual(stats.next_page, 3)
        self.assertIn("35", stats.note)

    @override_settings(TWOGIS_API_KEY="demo-2gis-key")
    def test_search_organizations_twogis_start_page_above_demo_limit_raises_clear_error(
        self,
    ) -> None:
        clear_city_id_cache()
        city_resp = MagicMock(status_code=200)
        city_resp.json.return_value = {
            "meta": {"code": 200},
            "result": {
                "total": 1,
                "items": [
                    {
                        "id": "4504222397630333",
                        "name": "Москва",
                        "type": "adm_div",
                        "subtype": "city",
                    }
                ],
            },
        }
        demo_limit_resp = MagicMock(status_code=200)
        demo_limit_resp.json.return_value = {
            "meta": {
                "code": 400,
                "error": {"message": "Page parameter must be <= 5 for demo key"},
            },
        }

        with (
            patch(
                "apps.courts.discovery.twogis_search.requests.get",
                side_effect=[city_resp, demo_limit_resp],
            ),
            self.assertRaises(TwoGisSearchError) as ctx,
        ):
            search_organizations_twogis(
                city="Москва",
                venue_sport="tennis",
                max_results=10,
                start_page=6,
            )

        self.assertIn("1–5", str(ctx.exception))
        self.assertIn("демо-ключа", str(ctx.exception))

    @override_settings(
        YANDEX_SEARCH_API_KEY="ya-search-key",
        YANDEX_GEOCODER_API_KEY="",
    )
    def test_search_organizations_yandex_pagination_and_skip_existing(self) -> None:
        def _make_feature(idx: int) -> dict:
            return {
                "geometry": {"coordinates": [37.6 + idx * 0.001, 55.75]},
                "properties": {
                    "name": f"Теннис Арена #{idx}",
                    "CompanyMetaData": {
                        "id": f"ya-{idx}",
                        "name": f"Теннис Арена #{idx}",
                        "address": f"Россия, Москва, ул. Теннисная, {idx}",
                        "Categories": [{"name": "Теннисный клуб"}],
                    },
                },
            }

        resp = MagicMock(status_code=200)
        resp.json.return_value = {
            "properties": {"ResponseMetaData": {"SearchResponse": {"found": 90}}},
            "features": [_make_feature(i) for i in range(21, 71)],
        }

        stats = OrgSearchStats()
        skip_ids = {f"ya-{i}" for i in range(21, 31)}
        with patch(
            "apps.courts.discovery.yandex_search.requests.get",
            return_value=resp,
        ) as mock_get:
            orgs = search_organizations_yandex(
                city="Москва",
                venue_sport="tennis",
                max_results=10,
                start_page=3,
                skip_predicate=lambda org: org.external_id in skip_ids,
                stats=stats,
            )

        self.assertEqual(len(orgs), 10)
        self.assertEqual(orgs[0].external_id, "ya-31")
        self.assertEqual(orgs[-1].external_id, "ya-40")
        call_params = mock_get.call_args.kwargs["params"]
        self.assertEqual(call_params["skip"], 20)
        self.assertEqual(stats.start_page, 3)
        self.assertEqual(stats.last_page, 4)
        self.assertEqual(stats.skipped_existing, 10)
        self.assertTrue(stats.has_more)
        self.assertEqual(stats.next_page, 5)
        self.assertEqual(stats.api_total, 90)

    @override_settings(TWOGIS_API_KEY="commercial-2gis-key")
    def test_execute_discovery_run_skips_existing_courts_and_prior_candidates(
        self,
    ) -> None:
        clear_city_id_cache()
        Court.objects.create(
            name="Уже На Сайте Корт",
            slug="uzhe-na-saite-kort",
            city="Самара",
            address="ул. Волжская, 10",
            is_active=True,
        )
        prev_run = CourtDiscoveryRun.objects.create(
            city="Самара",
            provider=CourtDiscoveryProvider.TWOGIS,
            venue_sport=VenueSport.TENNIS,
            status=CourtDiscoveryRunStatus.COMPLETED,
        )
        CourtDiscoveryCandidate.objects.create(
            run=prev_run,
            external_source=CourtDiscoveryProvider.TWOGIS,
            external_id="2gis-prior-rejected",
            name="Прошлый Отклонённый Клуб",
            city="Самара",
            address="ул. Самарская, 20",
            status=CourtDiscoveryCandidateStatus.REJECTED,
        )

        city_resp = MagicMock(status_code=200)
        city_resp.json.return_value = {
            "meta": {"code": 200},
            "result": {
                "total": 1,
                "items": [
                    {
                        "id": "4504222397630444",
                        "name": "Самара",
                        "type": "adm_div",
                        "subtype": "city",
                    }
                ],
            },
        }
        page2_resp = MagicMock(status_code=200)
        page2_resp.json.return_value = {
            "meta": {"code": 200},
            "result": {
                "total": 30,
                "items": [
                    {
                        "id": "2gis-existing-court",
                        "type": "branch",
                        "name": "Уже На Сайте Корт",
                        "address_name": "ул. Волжская, 10",
                        "rubrics": [{"name": "Теннисные корты"}],
                        "contact_groups": [
                            {"contacts": [{"type": "phone", "text": "+78461112233"}]}
                        ],
                    },
                    {
                        "id": "2gis-prior-rejected",
                        "type": "branch",
                        "name": "Прошлый Отклонённый Клуб",
                        "address_name": "ул. Самарская, 20",
                        "rubrics": [{"name": "Теннисные корты"}],
                        "contact_groups": [
                            {"contacts": [{"type": "phone", "text": "+78461112234"}]}
                        ],
                    },
                    {
                        "id": "2gis-fresh-1",
                        "type": "branch",
                        "name": "Свежий Теннисный Клуб 1",
                        "address_name": "ул. Новая, 1",
                        "rubrics": [{"name": "Теннисные корты"}],
                        "contact_groups": [
                            {"contacts": [{"type": "phone", "text": "+78461112235"}]}
                        ],
                    },
                    {
                        "id": "2gis-fresh-2",
                        "type": "branch",
                        "name": "Свежий Теннисный Клуб 2",
                        "address_name": "ул. Новая, 2",
                        "rubrics": [{"name": "Теннисные корты"}],
                        "contact_groups": [
                            {"contacts": [{"type": "phone", "text": "+78461112236"}]}
                        ],
                    },
                ]
                + [
                    {
                        "id": f"2gis-extra-{i}",
                        "type": "branch",
                        "name": f"Доп Теннис {i}",
                        "address_name": f"ул. Доп, {i}",
                        "rubrics": [{"name": "Теннисные корты"}],
                        "contact_groups": [
                            {"contacts": [{"type": "phone", "text": f"+7846111224{i}"}]}
                        ],
                    }
                    for i in range(6)
                ],
            },
        }

        run = CourtDiscoveryRun.objects.create(
            city="Самара",
            provider=CourtDiscoveryProvider.TWOGIS,
            venue_sport=VenueSport.TENNIS,
            max_results=2,
            start_page=2,
            skip_existing=True,
            use_llm=False,
        )
        with patch(
            "apps.courts.discovery.twogis_search.requests.get",
            side_effect=[city_resp, page2_resp],
        ):
            execute_discovery_run(run.pk)

        run.refresh_from_db()
        self.assertEqual(run.status, CourtDiscoveryRunStatus.COMPLETED)
        self.assertEqual(run.skipped_existing_count, 2)
        self.assertEqual(run.created_count, 2)
        self.assertEqual(run.duplicate_count, 0)
        self.assertEqual(run.pages_fetched, 1)
        self.assertEqual(run.last_page, 2)
        self.assertTrue(run.has_more_pages)
        self.assertEqual(run.next_page, 2)
        created_ids = list(
            CourtDiscoveryCandidate.objects.filter(run=run).values_list(
                "external_id", flat=True
            )
        )
        self.assertEqual(sorted(created_ids), ["2gis-fresh-1", "2gis-fresh-2"])


class CourtDiscoveryAdminTestCase(TestCase):
    """Тесты страниц автопоиска и массового импорта в Django Admin."""

    def setUp(self) -> None:
        self.superuser = User.objects.create_superuser(
            email="discovery-admin@example.test",
            password="test-only-password",
        )
        self.client.force_login(self.superuser)

    def test_start_discovery_from_admin_changelist(self) -> None:
        from apps.core.models import City

        City.objects.create(name="Москва", region="Москва", settlement_type="city")
        City.objects.create(name="Московский", region="Москва", settlement_type="city")

        changelist_url = reverse("admin:courts_courtdiscoveryrun_changelist")
        resp = self.client.get(changelist_url, secure=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Запустить поиск кортов и клубов по городу")
        self.assertContains(resp, "cd-nav-wrap")
        self.assertContains(resp, "cd-kpi-grid")
        self.assertContains(resp, "courts_discovery.css")
        self.assertContains(resp, "js/city_autocomplete.js")
        self.assertContains(resp, "js/admin_court_discovery.js")
        self.assertContains(resp, 'class="city-autocomplete-input"')

        suggest_resp = self.client.get("/api/cities/?q=моск", secure=True)
        self.assertEqual(suggest_resp.status_code, 200)
        suggest_labels = [item["label"] for item in suggest_resp.json()]
        self.assertIn("Москва", suggest_labels)
        self.assertIn("Московский", suggest_labels)

        start_url = reverse("admin:courts_courtdiscoveryrun_start")
        with patch("apps.courts.admin.start_discovery_run_async") as mock_async:
            post_resp = self.client.post(
                start_url,
                {
                    "city": "москва",
                    "provider": CourtDiscoveryProvider.TWOGIS,
                    "venue_sport": VenueSport.TENNIS,
                    "max_results": "20",
                    "use_llm": "1",
                },
                secure=True,
            )
        self.assertEqual(post_resp.status_code, 302)
        run = CourtDiscoveryRun.objects.get(city="Москва")
        self.assertEqual(run.provider, CourtDiscoveryProvider.TWOGIS)
        mock_async.assert_called_once_with(run.pk)

        run_change_url = reverse("admin:courts_courtdiscoveryrun_change", args=[run.pk])
        run_change_resp = self.client.get(run_change_url, secure=True)
        self.assertEqual(run_change_resp.status_code, 200)
        self.assertContains(run_change_resp, "cd-nav-wrap")
        self.assertContains(run_change_resp, "Москва")
        self.assertContains(run_change_resp, "2ГИС (Places API)")

    @override_settings(
        TWOGIS_API_KEY="",
        YANDEX_SEARCH_API_KEY="",
        YANDEX_GEOCODER_API_KEY="geocoder-key-only",
    )
    def test_admin_badges_do_not_show_false_green_yandex_with_geocoder_only(
        self,
    ) -> None:
        changelist_url = reverse("admin:courts_courtdiscoveryrun_changelist")
        resp = self.client.get(changelist_url, secure=True)
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "Яндекс Поиск ✓")
        self.assertContains(resp, "2ГИС не задан")
        self.assertContains(resp, "Яндекс Поиск не задан")
        self.assertContains(resp, "cd-warn-banner")
        self.assertContains(resp, 'name="provider"')

    @override_settings(
        TWOGIS_API_KEY="demo-2gis-key",
        YANDEX_SEARCH_API_KEY="",
    )
    def test_admin_badges_and_default_provider_with_twogis_key(self) -> None:
        changelist_url = reverse("admin:courts_courtdiscoveryrun_changelist")
        resp = self.client.get(changelist_url, secure=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "2ГИС ✓")
        self.assertNotContains(resp, "cd-warn-banner")
        self.assertContains(resp, '<option value="2gis" selected>')

    def test_candidate_change_and_bulk_import_action(self) -> None:
        run = CourtDiscoveryRun.objects.create(
            city="Сочи",
            venue_sport=VenueSport.TENNIS,
            status=CourtDiscoveryRunStatus.COMPLETED,
        )
        cand = CourtDiscoveryCandidate.objects.create(
            run=run,
            name="Адлер Теннис",
            city="Сочи",
            address="ул. Ленина, 5",
            description="Клуб в Сочи с 3 крытыми кортами.",
            is_indoor=True,
            indoor_surfaces=["hard"],
            latitude=Decimal("43.430000"),
            longitude=Decimal("39.920000"),
            status=CourtDiscoveryCandidateStatus.READY,
        )

        change_url = reverse(
            "admin:courts_courtdiscoverycandidate_change", args=[cand.pk]
        )
        resp = self.client.get(change_url, secure=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Адлер Теннис")
        self.assertContains(resp, "cd-nav-wrap")
        self.assertContains(resp, "js/city_autocomplete.js")

        list_url = reverse("admin:courts_courtdiscoverycandidate_changelist")
        list_resp = self.client.get(list_url, secure=True)
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, "cd-summary-strip")
        self.assertContains(list_resp, "cd-pill")

        with patch(
            "apps.courts.admin.import_candidate_to_court",
            return_value=(MagicMock(pk=1), 0, 0),
        ) as mock_import:
            action_resp = self.client.post(
                list_url,
                {
                    "action": "import_selected_candidates",
                    "_selected_action": [str(cand.pk)],
                },
                secure=True,
            )
        self.assertEqual(action_resp.status_code, 302)
        mock_import.assert_called_once()

    def test_admin_launch_pagination_skip_existing_hints_and_continue_prefill(
        self,
    ) -> None:
        changelist_url = reverse("admin:courts_courtdiscoveryrun_changelist")
        resp = self.client.get(changelist_url, secure=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'name="start_page"')
        self.assertContains(resp, 'name="skip_existing"')
        self.assertContains(resp, "cd-tip-btn")
        self.assertContains(resp, "cd-help-box")
        self.assertContains(resp, "cd-launch-preview")
        self.assertContains(resp, "Пропускать уже существующие")

        start_url = reverse("admin:courts_courtdiscoveryrun_start")
        with patch("apps.courts.admin.start_discovery_run_async") as mock_async:
            post_resp = self.client.post(
                start_url,
                {
                    "city": "Казань",
                    "provider": CourtDiscoveryProvider.YANDEX_SEARCH,
                    "venue_sport": VenueSport.PADEL,
                    "max_results": "25",
                    "start_page": "3",
                    "skip_existing": "1",
                    "use_llm": "1",
                },
                secure=True,
            )
        self.assertEqual(post_resp.status_code, 302)
        run = CourtDiscoveryRun.objects.get(city="Казань")
        self.assertEqual(run.start_page, 3)
        self.assertTrue(run.skip_existing)
        self.assertEqual(run.max_results, 25)
        mock_async.assert_called_once_with(run.pk)

        run.status = CourtDiscoveryRunStatus.COMPLETED
        run.last_page = 5
        run.next_page = 6
        run.has_more_pages = True
        run.skipped_existing_count = 12
        run.pagination_note = "Всего в источнике ~80 (≈8 стр.). Следующая страница: 6."
        run.save()

        list_after = self.client.get(changelist_url, secure=True)
        self.assertEqual(list_after.status_code, 200)
        self.assertContains(list_after, "Стр. 3–5")
        self.assertContains(list_after, "Без дублей")
        self.assertContains(list_after, "Со стр. 6 →")
        self.assertContains(list_after, f"continue_from={run.pk}")

        continue_resp = self.client.get(
            f"{changelist_url}?continue_from={run.pk}", secure=True
        )
        self.assertEqual(continue_resp.status_code, 200)
        self.assertContains(continue_resp, 'value="Казань"')
        self.assertContains(continue_resp, 'value="6"')
        self.assertContains(continue_resp, "Форма заполнена для продолжения запуска")

        change_url = reverse("admin:courts_courtdiscoveryrun_change", args=[run.pk])
        change_resp = self.client.get(change_url, secure=True)
        self.assertEqual(change_resp.status_code, 200)
        self.assertContains(change_resp, "Продолжить со стр. 6 →")
        self.assertContains(change_resp, "Пропущено существующих: 12")
        self.assertContains(change_resp, "Всего в источнике ~80")

    def test_bulk_import_action_skips_duplicate_candidates(self) -> None:
        existing_court = Court.objects.create(
            name="Дублируемый Корт",
            slug="dubliruemyj-kort",
            city="Сочи",
            address="ул. Морская, 1",
            is_active=True,
        )
        run = CourtDiscoveryRun.objects.create(
            city="Сочи",
            venue_sport=VenueSport.TENNIS,
            status=CourtDiscoveryRunStatus.COMPLETED,
        )
        dup_cand = CourtDiscoveryCandidate.objects.create(
            run=run,
            name="Дублируемый Корт",
            city="Сочи",
            address="ул. Морская, 1",
            duplicate_of=existing_court,
            status=CourtDiscoveryCandidateStatus.DUPLICATE,
        )
        ready_cand = CourtDiscoveryCandidate.objects.create(
            run=run,
            name="Новый Корт Сочи",
            city="Сочи",
            address="ул. Горная, 9",
            status=CourtDiscoveryCandidateStatus.READY,
        )

        list_url = reverse("admin:courts_courtdiscoverycandidate_changelist")
        with patch(
            "apps.courts.admin.import_candidate_to_court",
            return_value=(MagicMock(pk=99), 0, 0),
        ) as mock_import:
            action_resp = self.client.post(
                list_url,
                {
                    "action": "import_selected_candidates",
                    "_selected_action": [str(dup_cand.pk), str(ready_cand.pk)],
                },
                secure=True,
            )

        self.assertEqual(action_resp.status_code, 302)
        mock_import.assert_called_once()
        self.assertEqual(mock_import.call_args.args[0].pk, ready_cand.pk)
