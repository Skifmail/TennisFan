"""Интеграционные и модульные тесты автопоиска кортов и клиента GigaChat."""

from __future__ import annotations

import io
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from PIL import Image

from apps.core.gigachat import GigaChatClient, extract_json_object
from apps.core.sports import VenueSport
from apps.courts.discovery.llm_enricher import enrich_court_with_gigachat
from apps.courts.discovery.pipeline import (
    execute_discovery_run,
    find_duplicate_court,
    import_candidate_to_court,
)
from apps.courts.discovery.scraper import WebsiteScrapeResult
from apps.courts.discovery.yandex_search import (
    DiscoveredOrg,
    _parse_feature,
    _strip_city_prefix_from_address,
)
from apps.courts.models import (
    Court,
    CourtDiscoveryCandidate,
    CourtDiscoveryCandidateStatus,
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
                    "venue_sport": VenueSport.TENNIS,
                    "max_results": "20",
                    "use_llm": "1",
                },
                secure=True,
            )
        self.assertEqual(post_resp.status_code, 302)
        run = CourtDiscoveryRun.objects.get(city="Москва")
        mock_async.assert_called_once_with(run.pk)

        run_change_url = reverse("admin:courts_courtdiscoveryrun_change", args=[run.pk])
        run_change_resp = self.client.get(run_change_url, secure=True)
        self.assertEqual(run_change_resp.status_code, 200)
        self.assertContains(run_change_resp, "cd-nav-wrap")
        self.assertContains(run_change_resp, "Москва")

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
