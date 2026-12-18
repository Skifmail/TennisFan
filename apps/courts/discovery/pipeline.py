"""Конвейер автопоиска кортов: запуск, проверка дублей, скачивание фото и импорт в каталог."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import urlparse

import requests
from django.core.files.base import ContentFile
from django.db import close_old_connections
from django.utils import timezone
from loguru import logger

from apps.content.utils import generate_unique_slug
from apps.core.geo import (
    GeoRegion,
    is_moscow_city_name,
    normalize_geo_text,
    oblast_geo_area_for_city,
)
from apps.core.gigachat import GigaChatClient
from apps.courts.models import (
    Court,
    CourtDiscoveryCandidate,
    CourtDiscoveryCandidateStatus,
    CourtDiscoveryProvider,
    CourtDiscoveryRun,
    CourtDiscoveryRunStatus,
    CourtPhoto,
    CourtScheduleSource,
)
from apps.courts.schedule.providers.base import BROWSER_USER_AGENT
from apps.courts.schedule.sync import sync_all_sources
from config.validators import MAX_IMAGE_UPLOAD_BYTES

from .base import (
    DiscoveredOrg,
    OrgSearchError,
    OrgSearchStats,
    is_placeholder_address,
    merge_photo_candidates,
    resolve_clean_address,
)
from .llm_enricher import build_directory_description, enrich_court_with_gigachat
from .scraper import scrape_club_website
from .twogis_search import (
    get_twogis_api_key,
    search_organizations_twogis,
)
from .yandex_maps import YandexMapsPlace, lookup_yandex_maps_place
from .yandex_search import (
    get_yandex_search_api_key,
    search_organizations_yandex,
)

# Порог расстояния (метры) для распознавания дубля по координатам.
_DUPLICATE_DISTANCE_METERS = 150.0


def _haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Расстояние между двумя GPS-точками в метрах."""
    r = 6_371_000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    )
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _norm_host(url: str) -> str:
    """Нормализованный домен сайта без www."""
    if not url:
        return ""
    parsed = urlparse(url if "://" in url else f"https://{url}")
    return parsed.netloc.lower().removeprefix("www.")


@dataclass(slots=True)
class _VenueFingerprint:
    """Нормализованный «отпечаток» существующего корта или прошлого кандидата."""

    name: str
    city: str
    address: str
    host: str
    latitude: float | None
    longitude: float | None
    court: Court | None = None


def _matches_venue_fingerprint(
    org: DiscoveredOrg,
    *,
    org_name: str,
    org_city: str,
    org_addr: str,
    org_host: str,
    fp: _VenueFingerprint,
) -> bool:
    """Проверить совпадение найденной организации с нормализованной записью каталога."""
    if org_name and fp.name == org_name and (not fp.city or fp.city == org_city):
        return True

    if (
        org_addr
        and fp.address
        and org_addr == fp.address
        and (not fp.city or fp.city == org_city)
    ):
        return True

    if (
        org.latitude is not None
        and org.longitude is not None
        and fp.latitude is not None
        and fp.longitude is not None
    ):
        dist = _haversine_meters(
            org.latitude,
            org.longitude,
            fp.latitude,
            fp.longitude,
        )
        if dist <= _DUPLICATE_DISTANCE_METERS:
            if org_host and org_host == fp.host:
                return True
            if org_name and fp.name and (org_name in fp.name or fp.name in org_name):
                return True
            if dist <= 60.0:
                return True

    return False


class _ExistingVenueIndex:
    """Предзагруженный индекс существующих кортов и прошлых кандидатов автопоиска."""

    def __init__(
        self,
        *,
        court_entries: list[_VenueFingerprint],
        candidate_entries: list[_VenueFingerprint],
        candidate_external_keys: set[tuple[str, str]],
    ) -> None:
        self._court_entries = court_entries
        self._candidate_entries = candidate_entries
        self._candidate_external_keys = candidate_external_keys

    @classmethod
    def build(
        cls,
        *,
        exclude_run_id: int | None = None,
        include_candidates: bool = False,
    ) -> _ExistingVenueIndex:
        """Загрузить в память существующие корты и (опционально) прошлых кандидатов."""
        court_entries: list[_VenueFingerprint] = []
        for court in Court.objects.only(
            "id", "name", "city", "address", "website", "latitude", "longitude"
        ):
            court_entries.append(
                _VenueFingerprint(
                    name=normalize_geo_text(court.name),
                    city=normalize_geo_text(court.city),
                    address=normalize_geo_text(court.address),
                    host=_norm_host(court.website),
                    latitude=(
                        float(court.latitude) if court.latitude is not None else None
                    ),
                    longitude=(
                        float(court.longitude) if court.longitude is not None else None
                    ),
                    court=court,
                )
            )

        candidate_entries: list[_VenueFingerprint] = []
        candidate_external_keys: set[tuple[str, str]] = set()
        if include_candidates:
            cand_qs = CourtDiscoveryCandidate.objects.only(
                "external_source",
                "external_id",
                "name",
                "city",
                "address",
                "website",
                "latitude",
                "longitude",
            )
            if exclude_run_id is not None:
                cand_qs = cand_qs.exclude(run_id=exclude_run_id)
            for cand in cand_qs:
                ext_id = (cand.external_id or "").strip()
                ext_src = (cand.external_source or "").strip()
                if ext_id:
                    candidate_external_keys.add((ext_src, ext_id))
                candidate_entries.append(
                    _VenueFingerprint(
                        name=normalize_geo_text(cand.name),
                        city=normalize_geo_text(cand.city),
                        address=normalize_geo_text(cand.address),
                        host=_norm_host(cand.website),
                        latitude=(
                            float(cand.latitude) if cand.latitude is not None else None
                        ),
                        longitude=(
                            float(cand.longitude)
                            if cand.longitude is not None
                            else None
                        ),
                    )
                )

        return cls(
            court_entries=court_entries,
            candidate_entries=candidate_entries,
            candidate_external_keys=candidate_external_keys,
        )

    def find_duplicate_court(self, org: DiscoveredOrg) -> Court | None:
        """Найти совпадающий корт среди уже опубликованных в каталоге ``Court``."""
        org_name = normalize_geo_text(org.name)
        org_city = normalize_geo_text(org.city)
        org_addr = normalize_geo_text(org.address)
        org_host = _norm_host(org.website)

        for fp in self._court_entries:
            if _matches_venue_fingerprint(
                org,
                org_name=org_name,
                org_city=org_city,
                org_addr=org_addr,
                org_host=org_host,
                fp=fp,
            ):
                return fp.court
        return None

    def is_existing(self, org: DiscoveredOrg) -> bool:
        """Проверить, есть ли организация уже на сайте или среди прошлых кандидатов."""
        ext_id = (org.external_id or "").strip()
        ext_src = (org.external_source or "").strip()
        if ext_id and (ext_src, ext_id) in self._candidate_external_keys:
            return True

        org_name = normalize_geo_text(org.name)
        org_city = normalize_geo_text(org.city)
        org_addr = normalize_geo_text(org.address)
        org_host = _norm_host(org.website)

        for fp in self._court_entries:
            if _matches_venue_fingerprint(
                org,
                org_name=org_name,
                org_city=org_city,
                org_addr=org_addr,
                org_host=org_host,
                fp=fp,
            ):
                return True

        for fp in self._candidate_entries:
            if _matches_venue_fingerprint(
                org,
                org_name=org_name,
                org_city=org_city,
                org_addr=org_addr,
                org_host=org_host,
                fp=fp,
            ):
                return True

        return False


def find_duplicate_court(org: DiscoveredOrg) -> Court | None:
    """Найти возможный дубль корта в существующем каталоге ``Court``."""
    return _ExistingVenueIndex.build(include_candidates=False).find_duplicate_court(org)


def _resolve_region_and_geo_area(city: str) -> tuple[str, int | None]:
    """Определить ``region`` и ``geo_area_id`` для Москвы и области."""
    if is_moscow_city_name(city):
        return str(GeoRegion.MOSCOW), None
    oblast_area = oblast_geo_area_for_city(city)
    if oblast_area is not None:
        return str(GeoRegion.MOSCOW_OBLAST), int(oblast_area.pk)
    return "", None


def get_default_discovery_provider() -> str:
    """Выбрать источник поиска по умолчанию с учётом настроенных API-ключей."""
    if get_twogis_api_key():
        return str(CourtDiscoveryProvider.TWOGIS)
    if get_yandex_search_api_key():
        return str(CourtDiscoveryProvider.YANDEX_SEARCH)
    return str(CourtDiscoveryProvider.TWOGIS)


def _search_organizations_for_run(
    run: CourtDiscoveryRun,
    *,
    skip_predicate: Callable[[DiscoveredOrg], bool] | None = None,
    stats: OrgSearchStats | None = None,
) -> list[DiscoveredOrg]:
    """Запросить организации у провайдера, выбранного для данного запуска."""
    if run.provider == CourtDiscoveryProvider.YANDEX_SEARCH:
        return search_organizations_yandex(
            city=run.city,
            venue_sport=run.venue_sport,
            max_results=run.max_results,
            start_page=run.start_page,
            skip_predicate=skip_predicate,
            stats=stats,
        )
    return search_organizations_twogis(
        city=run.city,
        venue_sport=run.venue_sport,
        max_results=run.max_results,
        start_page=run.start_page,
        skip_predicate=skip_predicate,
        stats=stats,
    )


def _apply_yandex_maps_fallback(
    org: DiscoveredOrg,
    *,
    venue_sport: str,
) -> YandexMapsPlace | None:
    """Дозаполнить контакты, часы и фото из публичных Яндекс Карт.

    Вызывается только для организаций из 2ГИС, у которых API не вернул ни одного
    контакта (сайт/телефон/WhatsApp отсутствуют — типичная ситуация без права
    ``contact_groups``), либо если вместо адреса вернулась служебная заглушка
    вроде «Объект». Найденные поля записываются в ``DiscoveredOrg`` и
    сохраняются в ``raw_source_data`` кандидата.

    Args:
        org: Организация из 2ГИС (изменяется на месте).
        venue_sport: Ожидаемый вид спорта для выбора ветки организации.

    Returns:
        YandexMapsPlace | None: Найденные данные Яндекс Карт либо None.
    """
    if org.external_source != "2gis":
        return None
    org.address = resolve_clean_address(
        org.address,
        full_address=org.full_address,
        city=org.city,
    )
    has_contacts = bool(org.website or org.phone or org.whatsapp)
    if has_contacts and not is_placeholder_address(org.address):
        return None
    place = lookup_yandex_maps_place(
        name=org.name,
        city=org.city,
        address=org.address or org.full_address,
        latitude=org.latitude,
        longitude=org.longitude,
        venue_sport=venue_sport,
    )
    if place is None:
        return None
    if place.website and not org.website:
        org.website = place.website
    if place.phone and not org.phone:
        org.phone = place.phone
    if place.whatsapp and not org.whatsapp:
        org.whatsapp = place.whatsapp
    if place.working_hours and not org.working_hours:
        org.working_hours = place.working_hours
    if not org.address and place.matched_address:
        org.address = resolve_clean_address(
            "",
            full_address=place.matched_address,
            city=org.city,
        )
    summary: dict[str, object] = {
        "matched_name": place.matched_name,
        "matched_address": place.matched_address,
        "website": place.website or "",
        "phone": place.phone or "",
        "whatsapp": place.whatsapp or "",
        "working_hours": place.working_hours or "",
        "categories": place.categories,
        "photos_count": len(place.photo_candidates),
    }
    org.raw["yandex_maps_fallback"] = summary
    return place


def execute_discovery_run(run_id: int) -> CourtDiscoveryRun:
    """Выполнить полный цикл автопоиска кортов для ``CourtDiscoveryRun``."""
    run: CourtDiscoveryRun = CourtDiscoveryRun.objects.get(pk=run_id)
    run.status = CourtDiscoveryRunStatus.RUNNING
    run.error_message = ""
    run.save(update_fields=["status", "error_message"])

    existing_index = _ExistingVenueIndex.build(
        exclude_run_id=run.pk,
        include_candidates=run.skip_existing,
    )
    search_stats = OrgSearchStats(start_page=run.start_page)

    try:
        orgs = _search_organizations_for_run(
            run,
            skip_predicate=existing_index.is_existing if run.skip_existing else None,
            stats=search_stats,
        )
    except OrgSearchError as exc:
        run.status = CourtDiscoveryRunStatus.FAILED
        run.error_message = str(exc)
        run.skipped_existing_count = search_stats.skipped_existing
        run.pages_fetched = search_stats.pages_fetched
        run.last_page = search_stats.last_page
        run.next_page = None
        run.has_more_pages = False
        run.pagination_note = search_stats.note[:255]
        run.finished_at = timezone.now()
        run.save(
            update_fields=[
                "status",
                "error_message",
                "skipped_existing_count",
                "pages_fetched",
                "last_page",
                "next_page",
                "has_more_pages",
                "pagination_note",
                "finished_at",
            ]
        )
        return run

    skipped_existing_count = search_stats.skipped_existing
    if run.skip_existing:
        # Страховочный фильтр на случай обхода skip_predicate (например, в моках/обёртках).
        filtered_orgs: list[DiscoveredOrg] = []
        for org in orgs:
            if existing_index.is_existing(org):
                skipped_existing_count += 1
                continue
            filtered_orgs.append(org)
        orgs = filtered_orgs

    run.total_found = len(orgs)
    run.skipped_existing_count = skipped_existing_count
    run.pages_fetched = search_stats.pages_fetched
    run.last_page = search_stats.last_page
    run.next_page = search_stats.next_page
    run.has_more_pages = search_stats.has_more
    run.pagination_note = search_stats.note[:255]
    run.save(
        update_fields=[
            "total_found",
            "skipped_existing_count",
            "pages_fetched",
            "last_page",
            "next_page",
            "has_more_pages",
            "pagination_note",
        ]
    )

    llm_client = GigaChatClient() if run.use_llm else None
    region, geo_area_id = _resolve_region_and_geo_area(run.city)

    created_count = 0
    duplicate_count = 0

    try:
        for idx, org in enumerate(orgs, start=1):
            duplicate = existing_index.find_duplicate_court(org)
            if duplicate is not None:
                duplicate_count += 1

            # Если 2ГИС не отдал контакты, пробуем найти их на публичных Яндекс Картах.
            yandex_place: YandexMapsPlace | None = None
            if duplicate is None:
                yandex_place = _apply_yandex_maps_fallback(
                    org,
                    venue_sport=run.venue_sport,
                )

            # Для уже существующих в базе дублей не тратим квоту сайта и GigaChat.
            scrape = (
                scrape_club_website(org.website)
                if (duplicate is None and org.website)
                else None
            )
            enriched = None
            if (
                duplicate is None
                and run.use_llm
                and llm_client is not None
                and llm_client.is_configured
            ):
                enriched = enrich_court_with_gigachat(
                    name=org.name,
                    city=org.city,
                    address=org.address,
                    categories=org.categories,
                    working_hours=org.working_hours,
                    website_title=scrape.title if scrape else "",
                    website_meta=scrape.meta_description if scrape else "",
                    website_text=scrape.combined_text if scrape else "",
                    default_sport=run.venue_sport,
                    district=org.district,
                    client=llm_client,
                )

            extra_notes: list[str] = []
            if scrape and scrape.error:
                extra_notes.append(scrape.error)
            if enriched and enriched.review_notes:
                extra_notes.extend(enriched.review_notes)

            description = (
                enriched.description
                if enriched and enriched.description
                else build_directory_description(
                    name=org.name,
                    city=org.city,
                    address=org.address,
                    district=org.district,
                    categories=org.categories,
                    working_hours=org.working_hours,
                    venue_sport=run.venue_sport,
                )
            )
            website_photos = scrape.photo_candidates if scrape else []
            fallback_photos = yandex_place.photo_candidates if yandex_place else []
            if fallback_photos:
                photo_candidates = merge_photo_candidates(
                    website_photos, fallback_photos
                )
            else:
                photo_candidates = website_photos

            candidate = CourtDiscoveryCandidate(
                run=run,
                external_source=org.external_source or run.provider,
                external_id=org.external_id,
                name=org.name,
                venue_sport=(
                    enriched.venue_sport
                    if enriched and enriched.llm_used
                    else run.venue_sport
                ),
                city=org.city,
                address=org.address,
                district=(
                    (enriched.district if enriched and enriched.district else "")
                    or org.district
                )[:100],
                region=region,
                geo_area_id=geo_area_id,
                description=description,
                indoor_surfaces=enriched.indoor_surfaces if enriched else [],
                outdoor_surfaces=enriched.outdoor_surfaces if enriched else [],
                padel_surfaces=enriched.padel_surfaces if enriched else [],
                has_glass_walls=enriched.has_glass_walls if enriched else False,
                courts_count=enriched.courts_count if enriched else 1,
                has_lighting=enriched.has_lighting if enriched else True,
                is_indoor=enriched.is_indoor if enriched else False,
                is_outdoor=enriched.is_outdoor if enriched else False,
                racket_rental=enriched.racket_rental if enriched else False,
                has_parking=enriched.has_parking if enriched else False,
                racket_stringing=enriched.racket_stringing if enriched else False,
                has_training=enriched.has_training if enriched else False,
                sells_balls=enriched.sells_balls if enriched else False,
                sells_water=enriched.sells_water if enriched else False,
                multiple_payment_methods=(
                    enriched.multiple_payment_methods if enriched else False
                ),
                phone=org.phone,
                working_hours=(
                    org.working_hours or (enriched.working_hours if enriched else "")
                ),
                whatsapp=(
                    (scrape.whatsapp if scrape and scrape.whatsapp else "")
                    or org.whatsapp
                )[:20],
                website=org.website,
                latitude=(
                    Decimal(str(org.latitude)) if org.latitude is not None else None
                ),
                longitude=(
                    Decimal(str(org.longitude)) if org.longitude is not None else None
                ),
                rental_price_min=enriched.rental_price_min if enriched else None,
                rental_price_max=enriched.rental_price_max if enriched else None,
                photo_candidates=photo_candidates,
                detected_schedule_sources=(
                    scrape.detected_schedule_sources if scrape else []
                ),
                llm_used=bool(enriched and enriched.llm_used),
                raw_source_data=org.raw,
                duplicate_of=duplicate,
            )
            candidate.refresh_review_state(extra_notes=extra_notes)
            candidate.save()
            created_count += 1

            run.processed_count = idx
            run.created_count = created_count
            run.duplicate_count = duplicate_count
            run.save(
                update_fields=["processed_count", "created_count", "duplicate_count"]
            )

        run.status = CourtDiscoveryRunStatus.COMPLETED
        run.finished_at = timezone.now()
        run.save(update_fields=["status", "finished_at"])
    except Exception as exc:
        logger.exception("Ошибка выполнения CourtDiscoveryRun #{}: {}", run_id, exc)
        run.status = CourtDiscoveryRunStatus.FAILED
        run.error_message = str(exc)
        run.finished_at = timezone.now()
        run.save(update_fields=["status", "error_message", "finished_at"])

    return run


def start_discovery_run_async(run_id: int) -> threading.Thread:
    """Запустить ``execute_discovery_run`` в фоновом потоке (чтобы админка не таймаутилась)."""

    def _worker() -> None:
        close_old_connections()
        try:
            execute_discovery_run(run_id)
        finally:
            close_old_connections()

    thread = threading.Thread(
        target=_worker,
        name=f"court-discovery-{run_id}",
        daemon=True,
    )
    thread.start()
    return thread


def _download_image_bytes(url: str) -> tuple[bytes, str] | None:
    """Скачать изображение с сайта клуба и проверить, что это валидная картинка."""
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": BROWSER_USER_AGENT},
            timeout=12,
            allow_redirects=True,
        )
    except requests.RequestException as exc:
        logger.debug("Не удалось скачать фото {}: {}", url, exc)
        return None
    if resp.status_code != 200:
        return None
    content = resp.content
    if not content or len(content) > MAX_IMAGE_UPLOAD_BYTES:
        return None
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "png" in ctype or url.lower().endswith(".png"):
        ext = "png"
    elif "webp" in ctype or url.lower().endswith(".webp"):
        ext = "webp"
    else:
        ext = "jpg"
    return content, ext


def import_candidate_to_court(
    candidate: CourtDiscoveryCandidate,
    *,
    download_photos: bool = True,
    sync_schedule: bool = True,
) -> tuple[Court, int, int]:
    """Превратить кандидата автопоиска в ``Court``, загрузить фото и подключить расписание.

    Returns:
        tuple[Court, int, int]: (созданный Court, загружено_фото, синхронизировано_слотов).
    """
    if (
        candidate.status == CourtDiscoveryCandidateStatus.IMPORTED
        and candidate.imported_court is not None
    ):
        return candidate.imported_court, 0, 0

    slug = generate_unique_slug(
        model=Court,
        name=candidate.name,
        fallback="court",
        suffix_start=1,
    )
    court = Court.objects.create(
        name=candidate.name,
        slug=slug,
        venue_sport=candidate.venue_sport or "tennis",
        has_glass_walls=candidate.has_glass_walls,
        padel_surfaces=candidate.padel_surfaces,
        city=candidate.city,
        address=candidate.address or candidate.city,
        district=candidate.district,
        region=candidate.region,
        geo_area=candidate.geo_area,
        description=candidate.description,
        indoor_surfaces=candidate.indoor_surfaces,
        outdoor_surfaces=candidate.outdoor_surfaces,
        courts_count=candidate.courts_count or 1,
        has_lighting=candidate.has_lighting,
        is_indoor=candidate.is_indoor,
        is_outdoor=candidate.is_outdoor,
        racket_rental=candidate.racket_rental,
        has_parking=candidate.has_parking,
        racket_stringing=candidate.racket_stringing,
        has_training=candidate.has_training,
        sells_balls=candidate.sells_balls,
        sells_water=candidate.sells_water,
        multiple_payment_methods=candidate.multiple_payment_methods,
        phone=candidate.phone,
        working_hours=candidate.working_hours,
        whatsapp=candidate.whatsapp,
        website=candidate.website,
        latitude=candidate.latitude,
        longitude=candidate.longitude,
        price_per_hour=candidate.price_per_hour,
        rental_price_min=candidate.rental_price_min,
        rental_price_max=candidate.rental_price_max,
        is_active=True,
    )

    photos_saved = 0
    if download_photos:
        for idx, photo_url in enumerate(candidate.selected_photo_urls()):
            downloaded = _download_image_bytes(photo_url)
            if downloaded is None:
                continue
            data, ext = downloaded
            filename = f"discovered-{court.pk}-{idx + 1}.{ext}"
            try:
                if photos_saved == 0:
                    court.image.save(filename, ContentFile(data), save=True)
                else:
                    photo_obj = CourtPhoto(court=court, order=photos_saved)
                    photo_obj.image.save(filename, ContentFile(data), save=True)
                photos_saved += 1
            except Exception as exc:
                logger.warning(
                    "Не удалось сохранить фото {} для корта #{}: {}",
                    photo_url,
                    court.pk,
                    exc,
                )

    sources_created = 0
    for src in candidate.supported_schedule_sources():
        provider = str(src.get("provider") or "").strip()
        external_id = str(src.get("external_id") or "").strip()
        if not provider or not external_id:
            continue
        _, was_created = CourtScheduleSource.objects.get_or_create(
            court=court,
            provider=provider,
            external_id=external_id,
            defaults={
                "booking_url": str(src.get("booking_url") or "")[:500],
                "config": (
                    src.get("config") if isinstance(src.get("config"), dict) else {}
                ),
                "is_enabled": True,
            },
        )
        if was_created:
            sources_created += 1

    slots_synced = 0
    if sync_schedule and sources_created > 0:
        try:
            results = sync_all_sources(court_ids=[court.pk], max_workers=2)
            slots_synced = sum(r.slots_count for r in results if r.ok)
        except Exception as exc:
            logger.warning(
                "Ошибка синхронизации расписания после импорта корта #{}: {}",
                court.pk,
                exc,
            )

    candidate.imported_court = court
    candidate.status = CourtDiscoveryCandidateStatus.IMPORTED
    candidate.save(update_fields=["imported_court", "status", "updated_at"])

    return court, photos_saved, slots_synced
