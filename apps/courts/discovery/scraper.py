"""Сбор текста, контактов, фото и виджетов расписания с сайта теннисного клуба."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

import requests
from loguru import logger
from lxml import html as lxml_html

from apps.courts.schedule.detector import detect_schedule_sources_for_url
from apps.courts.schedule.providers.base import BROWSER_USER_AGENT

SCRAPE_TIMEOUT = 10
MAX_EXTRA_PAGES = 3
MAX_TEXT_CHARS = 9000
MAX_PHOTO_CANDIDATES = 8

_SUBPAGE_KW_RE = re.compile(
    r"(price|прайс|цен|arend|аренд|rent|court|корт|club|клуб|about|о-нас|contact|контакт|service|услуг|padel|падел)",
    re.IGNORECASE,
)
_SKIP_EXT_RE = re.compile(
    r"\.(pdf|docx?|xlsx?|zip|rar|mp4|webm|mp3|svg|ico|xml|json)(?:\?|$)",
    re.IGNORECASE,
)
_BAD_IMG_KW_RE = re.compile(
    r"(logo|icon|favicon|sprite|avatar|badge|banner-ad|pixel|counter|metrika|vk\.com|t\.me|whatsapp|telegram|instagram|youtube|arrow|close|menu|burger|star|check|phone|mail|map-pin|placeholder|loader|spinner)",
    re.IGNORECASE,
)
_WA_LINK_RE = re.compile(
    r"(?:wa\.me/|api\.whatsapp\.com/send\?phone=)(\+?\d{10,15})",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-zа-я0-9])(?=[A-ZА-Я])")
_TOKEN_SPLIT_RE = re.compile(r"[^a-zа-я0-9]+")
_REVIEW_TOKENS: frozenset[str] = frozenset(
    {
        "review",
        "reviews",
        "reviewed",
        "rating",
        "ratings",
        "testimonial",
        "testimonials",
        "feedback",
        "otzyv",
    }
)
_REVIEW_ATTRS: tuple[str, ...] = (
    "id",
    "class",
    "role",
    "itemprop",
    "itemtype",
    "data-name",
    "data-testid",
    "aria-label",
)
_STRUCTURAL_TAGS: frozenset[str] = frozenset({"html", "body", "main"})


@dataclass(slots=True)
class WebsiteScrapeResult:
    """Результат обхода сайта клуба."""

    url: str
    title: str = ""
    meta_description: str = ""
    combined_text: str = ""
    whatsapp: str = ""
    photo_candidates: list[dict[str, object]] = field(default_factory=list)
    detected_schedule_sources: list[dict[str, object]] = field(default_factory=list)
    pages_visited: int = 0
    error: str = ""


def _fetch_html(session: requests.Session, url: str) -> tuple[str, str] | None:
    """Скачать HTML-страницу, вернуть (final_url, html_text) либо None."""
    try:
        resp = session.get(url, timeout=SCRAPE_TIMEOUT, allow_redirects=True)
    except requests.RequestException as exc:
        logger.debug("Ошибка загрузки {}: {}", url, exc)
        return None
    if resp.status_code >= 400:
        return None
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if ctype and "html" not in ctype and "xml" not in ctype:
        return None
    return resp.url, resp.text[:400_000]


def _has_review_marker(value: str) -> bool:
    """Проверить, содержит ли значение атрибута признак блока отзывов/рейтинга."""
    if not value:
        return False
    spaced = _CAMEL_BOUNDARY_RE.sub(" ", value).lower()
    tokens = [token for token in _TOKEN_SPLIT_RE.split(spaced) if token]
    return any(
        token in _REVIEW_TOKENS
        or token.startswith("отзыв")
        or token.startswith("рейтинг")
        or token in ("оценка", "оценки", "оценок")
        for token in tokens
    )


def _is_review_related_element(el: lxml_html.HtmlElement) -> bool:
    """Определить, что элемент разметки относится к отзывам, оценкам или UGC."""
    for attr in _REVIEW_ATTRS:
        value = str(el.get(attr) or "").strip()
        if value and _has_review_marker(value):
            return True
    return False


def _extract_visible_text(doc: lxml_html.HtmlElement) -> str:
    """Извлечь видимый официальный текст страницы.

    Скрипты, стили и блоки отзывов/рейтингов пользователей исключаются:
    отзывы не являются официальными фактами о клубе и не должны попадать
    в описание кандидата.
    """
    tree = lxml_html.fromstring(lxml_html.tostring(doc, encoding="unicode"))
    for tag in tree.xpath("//script|//style|//noscript|//svg|//template"):
        parent = tag.getparent()
        if parent is not None:
            parent.remove(tag)
    for el in list(tree.iterdescendants()):
        if not isinstance(el.tag, str):
            continue
        if el.tag.lower() in _STRUCTURAL_TAGS:
            continue
        if _is_review_related_element(el):
            parent = el.getparent()
            if parent is not None:
                parent.remove(el)
    raw = " ".join(tree.itertext())
    return _WHITESPACE_RE.sub(" ", raw).strip()


def _extract_photos(
    doc: lxml_html.HtmlElement,
    *,
    base_url: str,
    seen: set[str],
    out: list[dict[str, object]],
) -> None:
    """Собрать кандидатов на фотографии кортов с HTML-страницы."""

    def add_candidate(raw_url: str, alt: str, *, is_og: bool = False) -> None:
        if len(out) >= MAX_PHOTO_CANDIDATES:
            return
        candidate = (raw_url or "").strip()
        if not candidate or candidate.startswith("data:"):
            return
        full_url = urljoin(base_url, candidate)
        parsed = urlparse(full_url)
        if parsed.scheme not in ("http", "https"):
            return
        if _SKIP_EXT_RE.search(parsed.path):
            return
        if not is_og and _BAD_IMG_KW_RE.search(f"{parsed.path} {alt}"):
            return
        norm = full_url.split("#", 1)[0]
        if norm in seen:
            return
        seen.add(norm)
        out.append(
            {
                "url": norm,
                "alt": (alt or "").strip()[:120],
                "selected": len(out) < 5,
                "is_main": len(out) == 0,
            }
        )

    for og in doc.xpath("//meta[@property='og:image']/@content"):
        add_candidate(str(og), "og:image", is_og=True)

    for img in doc.xpath("//img"):
        width_raw = str(img.get("width") or "").strip().rstrip("px")
        height_raw = str(img.get("height") or "").strip().rstrip("px")
        try:
            if width_raw.isdigit() and int(width_raw) < 220:
                continue
            if height_raw.isdigit() and int(height_raw) < 160:
                continue
        except ValueError:
            pass
        src = (
            img.get("data-original")
            or img.get("data-src")
            or img.get("data-lazy-src")
            or img.get("src")
            or ""
        )
        alt = str(img.get("alt") or "")
        add_candidate(str(src), alt)


def _find_subpage_links(
    doc: lxml_html.HtmlElement,
    *,
    base_url: str,
) -> list[str]:
    """Найти до MAX_EXTRA_PAGES релевантных внутренних страниц (цены, аренда, корты)."""
    base_host = urlparse(base_url).netloc.lower().removeprefix("www.")
    links: list[str] = []
    seen: set[str] = {base_url.rstrip("/")}

    for anchor in doc.xpath("//a[@href]"):
        href = str(anchor.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        full = urljoin(base_url, href).split("#", 1)[0]
        parsed = urlparse(full)
        if parsed.scheme not in ("http", "https"):
            continue
        host = parsed.netloc.lower().removeprefix("www.")
        if host != base_host:
            continue
        if _SKIP_EXT_RE.search(parsed.path):
            continue
        norm = full.rstrip("/")
        if norm in seen:
            continue
        text = " ".join(anchor.itertext()).strip()
        if _SUBPAGE_KW_RE.search(f"{parsed.path} {text}"):
            seen.add(norm)
            links.append(full)
            if len(links) >= MAX_EXTRA_PAGES:
                break
    return links


def scrape_club_website(url: str) -> WebsiteScrapeResult:
    """Обойти сайт клуба: собрать текст, фото, WhatsApp и виджеты онлайн-расписания."""
    clean_url = (url or "").strip()
    result = WebsiteScrapeResult(url=clean_url)
    if not clean_url:
        return result
    if "://" not in clean_url:
        clean_url = f"https://{clean_url}"
        result.url = clean_url

    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": BROWSER_USER_AGENT,
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.5",
        }
    )

    main_page = _fetch_html(session, clean_url)
    if main_page is None:
        result.error = "Не удалось открыть сайт клуба."
    else:
        final_url, html_text = main_page
        result.pages_visited = 1
        wa_match = _WA_LINK_RE.search(html_text)
        if wa_match:
            result.whatsapp = wa_match.group(1)[:20]

        try:
            doc = lxml_html.fromstring(html_text)
        except Exception as exc:
            result.error = f"Ошибка разбора HTML: {exc}"
            doc = None

        if doc is not None:
            titles = doc.xpath("//title/text()")
            if titles:
                result.title = _WHITESPACE_RE.sub(" ", str(titles[0])).strip()[:200]
            metas = doc.xpath("//meta[@name='description']/@content")
            if metas:
                result.meta_description = _WHITESPACE_RE.sub(
                    " ", str(metas[0])
                ).strip()[:400]

            text_chunks: list[str] = [_extract_visible_text(doc)[:4000]]
            seen_photos: set[str] = set()
            _extract_photos(
                doc,
                base_url=final_url,
                seen=seen_photos,
                out=result.photo_candidates,
            )

            for sub_url in _find_subpage_links(doc, base_url=final_url):
                sub_page = _fetch_html(session, sub_url)
                if sub_page is None:
                    continue
                sub_final, sub_html = sub_page
                result.pages_visited += 1
                if not result.whatsapp:
                    sub_wa = _WA_LINK_RE.search(sub_html)
                    if sub_wa:
                        result.whatsapp = sub_wa.group(1)[:20]
                try:
                    sub_doc = lxml_html.fromstring(sub_html)
                except Exception:
                    continue
                text_chunks.append(_extract_visible_text(sub_doc)[:2500])
                _extract_photos(
                    sub_doc,
                    base_url=sub_final,
                    seen=seen_photos,
                    out=result.photo_candidates,
                )

            result.combined_text = "\n\n".join(chunk for chunk in text_chunks if chunk)[
                :MAX_TEXT_CHARS
            ]

    # Детектор расписания (FindSport, VivaCRM, YCLIENTS, Reservi, LundaPadel, Go2Sport, S3 Booking)
    try:
        detected = detect_schedule_sources_for_url(clean_url)
        result.detected_schedule_sources = [
            {
                "provider": item.provider,
                "external_id": item.external_id,
                "booking_url": item.booking_url,
                "config": item.config,
                "supported": item.supported,
                "note": item.note,
            }
            for item in detected
        ]
    except Exception as exc:
        logger.debug("Ошибка автодетекта расписания для {}: {}", clean_url, exc)

    return result
