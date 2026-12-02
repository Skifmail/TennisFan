"""Теги для адресов уменьшенных копий изображений."""

from __future__ import annotations

from django import template

from apps.core.image_variants import (
    is_media_value,
    original_url,
    variant_url,
)

register = template.Library()


@register.filter(name="media_variant")
def media_variant(value: object, kind: str = "card") -> str:
    """Возвращает URL уменьшенной копии.

    Args:
        value: FieldFile или публичный URL медиа.
        kind: ``avatar``, ``thumb``, ``card`` или ``gallery``.

    Returns:
        str: Адрес копии. Если это не медиа проекта, возвращается исходная строка.
    """
    return variant_url(value, str(kind or "card"))


@register.inclusion_tag("includes/media_img.html")
def media_img(
    value: object,
    kind: str = "card",
    *,
    css_class: str = "",
    alt: str = "",
    loading: str = "lazy",
    width: str = "",
    height: str = "",
    fetchpriority: str = "",
    sizes: str = "",
    style: str = "",
) -> dict[str, object]:
    """Готовит тег ``<img>`` с WebP-копией и запасными адресами.

    Копия отдаётся в WebP, запасной вариант — JPEG, последний рубеж — оригинал.
    Порядок перечислен в ``data-fallback`` и разбирается ранним обработчиком
    из ``templates/base.html``, поэтому отсутствующая копия не превращается
    в битую картинку.

    Args:
        value: FieldFile или публичный URL медиа.
        kind: Вид копии из ``VARIANT_SPECS``.
        css_class: Значение атрибута ``class``.
        alt: Альтернативный текст.
        loading: ``lazy`` или ``eager``.
        width: Ширина для резервирования места.
        height: Высота для резервирования места.
        fetchpriority: Приоритет загрузки (``high`` для первого экрана).
        sizes: Значение атрибута ``sizes``.
        style: Инлайн-стили, если они уже есть у исходной разметки.

    Returns:
        dict[str, object]: Контекст шаблона ``includes/media_img.html``.
    """
    normalized_kind = str(kind or "card")
    if not is_media_value(value):
        return {
            "src": original_url(value),
            "fallback": "",
            "full": "",
            "css_class": css_class,
            "alt": alt,
            "loading": loading,
            "width": width,
            "height": height,
            "fetchpriority": fetchpriority,
            "sizes": sizes,
            "style": style,
        }
    jpeg = variant_url(value, normalized_kind, "jpg")
    full = original_url(value)
    fallback = "|".join(part for part in (jpeg, full) if part)
    return {
        "src": variant_url(value, normalized_kind, "webp"),
        "fallback": fallback,
        "full": full,
        "css_class": css_class,
        "alt": alt,
        "loading": loading,
        "width": width,
        "height": height,
        "fetchpriority": fetchpriority,
        "sizes": sizes,
        "style": style,
    }
