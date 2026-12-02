"""Уменьшенные копии изображений для карточек и аватаров.

Оригинал остаётся для полноразмерного просмотра. В списках используется
WebP с ограничением длинной стороны, чтобы не скачивать фото на сотни килобайт.
JPEG-копия пишется рядом: она нужна как запасной вариант для старых браузеров
и для уже прогретых кэшей.
"""

from __future__ import annotations

import hashlib
import io
from typing import Protocol

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import Storage, default_storage
from django.utils.encoding import uri_to_iri
from loguru import logger

CACHE_CONTROL = "public, max-age=2592000"

# Длинная сторона и качество копии. Карточка турнира на экране 72px, аватар меньше;
# 2–3x запас покрывает плотность экрана, магазин показывает фото крупнее.
# ``gallery`` — превью для сеток фотографий и лайтбоксов, ``thumb`` — плотные
# сетки кортов и тренировок, где карточка занимает 300–400px.
VARIANT_SPECS: dict[str, tuple[int, int]] = {
    "avatar": (160, 78),
    "thumb": (400, 78),
    "card": (640, 78),
    "gallery": (1280, 80),
}

# Порядок важен: первый формат считается основным.
VARIANT_FORMATS: tuple[str, ...] = ("webp", "jpg")

DEFAULT_FORMAT = "jpg"

CONTENT_TYPES: dict[str, str] = {
    "jpg": "image/jpeg",
    "webp": "image/webp",
}


class _Readable(Protocol):
    """Минимальный протокол потока: Django ``File`` не наследует ``BinaryIO``."""

    def read(self) -> bytes:
        """Читает остаток потока.

        Returns:
            bytes: Содержимое файла.
        """
        ...


def variant_key(original_name: str, kind: str, fmt: str = DEFAULT_FORMAT) -> str:
    """Стабильный ключ копии в хранилище.

    Args:
        original_name: Путь исходного файла в storage.
        kind: Вид копии, ключ из ``VARIANT_SPECS``.
        fmt: Формат копии, ключ из ``CONTENT_TYPES``.

    Returns:
        str: Ключ вида ``variants/<kind>/<hash>.<fmt>``.
    """
    digest = hashlib.sha1(original_name.encode("utf-8")).hexdigest()[:20]
    extension = fmt if fmt in CONTENT_TYPES else DEFAULT_FORMAT
    return f"variants/{kind}/{digest}.{extension}"


def name_from_media_url(url: str) -> str | None:
    """Достаёт ключ storage из публичного URL медиа.

    Args:
        url: Абсолютный или относительный URL файла.

    Returns:
        str | None: Ключ в хранилище либо None, если это не медиа проекта.
    """
    if not url:
        return None
    media_url = str(getattr(settings, "MEDIA_URL", "") or "")
    if media_url and url.startswith(media_url):
        return str(uri_to_iri(url[len(media_url) :].split("?", 1)[0]))
    marker = "/media/"
    if marker in url:
        return str(uri_to_iri(url.split(marker, 1)[1].split("?", 1)[0]))
    return None


def render_variant(data: bytes, kind: str, fmt: str = DEFAULT_FORMAT) -> bytes:
    """Уменьшает изображение до копии заданного вида.

    Args:
        data: Байты исходного изображения.
        kind: Вид копии из ``VARIANT_SPECS``.
        fmt: ``jpg`` или ``webp``.

    Returns:
        bytes: Закодированная копия.

    Raises:
        ValueError: Неизвестный вид или файл не открывается как изображение.
    """
    if kind not in VARIANT_SPECS:
        raise ValueError(f"Неизвестный вид копии: {kind}")
    return _encode(_resize(_prepare(data), kind), kind, fmt)


def variant_url(value: object, kind: str = "card", fmt: str = "webp") -> str:
    """URL уменьшенной копии либо исходный адрес, если ключ неизвестен.

    Args:
        value: FieldFile или строковый URL.
        kind: Вид копии.
        fmt: Формат копии.

    Returns:
        str: Адрес копии или исходный URL.
    """
    if kind not in VARIANT_SPECS:
        kind = "card"
    if fmt not in CONTENT_TYPES:
        fmt = DEFAULT_FORMAT
    name, storage = _source(value)
    if not name or storage is None:
        return original_url(value)
    return str(storage.url(variant_key(name, kind, fmt)))


def original_url(value: object) -> str:
    """Публичный адрес исходного файла.

    Args:
        value: FieldFile или строковый URL.

    Returns:
        str: Адрес оригинала либо пустая строка, если файла нет.
    """
    if isinstance(value, str):
        return value
    try:
        url = value.url  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        return ""
    return str(url) if url else ""


def avatar_urls(value: object) -> tuple[str, str]:
    """Адреса аватара: лёгкая WebP-копия и оригинал для подстраховки.

    Args:
        value: FieldFile, строковый URL или None.

    Returns:
        tuple[str, str]: Пара (копия, оригинал). Для внешнего адреса или пустого
        значения оба элемента равны исходному URL (либо пустой строке).
    """
    if not is_media_value(value):
        url = original_url(value)
        return url, url
    return variant_url(value, "avatar", "webp"), original_url(value)


def is_media_value(value: object) -> bool:
    """Проверяет, что значение указывает на файл проекта.

    Args:
        value: FieldFile или строковый URL.

    Returns:
        bool: True, если для значения можно построить копии.
    """
    name, storage = _source(value)
    return bool(name and storage is not None)


def ensure_display_variants(
    name: str,
    storage: Storage | None = None,
    *,
    kinds: tuple[str, ...] | None = None,
    formats: tuple[str, ...] | None = None,
    force: bool = False,
) -> list[str]:
    """Создаёт копии для карточек, аватаров и галерей.

    Args:
        name: Ключ исходного файла.
        storage: Хранилище. По умолчанию ``default_storage``.
        kinds: Виды копий. По умолчанию все из ``VARIANT_SPECS``.
        formats: Форматы. По умолчанию ``VARIANT_FORMATS``.
        force: Перезаписывать уже существующие копии.

    Returns:
        list[str]: Ключи записанных копий.
    """
    storage = storage or default_storage
    if not name or not storage.exists(name):
        return []
    selected_kinds = kinds or tuple(VARIANT_SPECS)
    selected_formats = formats or VARIANT_FORMATS
    with storage.open(name, "rb") as source:
        data = _read_all(source)
    prepared = _prepare(data)
    written: list[str] = []
    for kind in selected_kinds:
        resized = _resize(prepared, kind)
        for fmt in selected_formats:
            key = variant_key(name, kind, fmt)
            if not force and storage.exists(key):
                continue
            _put_bytes(storage, key, _encode(resized, kind, fmt), fmt)
            written.append(key)
    try:
        _set_cache_header(storage, name)
    except Exception as exc:
        logger.warning("Не удалось обновить кэш {}: {}", name, exc)
    if written:
        logger.info("Копии изображения {} записаны: {}", name, ", ".join(written))
    return written


def _prepare(data: bytes) -> object:
    """Открывает изображение и приводит его к RGB без поворота EXIF.

    Args:
        data: Байты исходного изображения.

    Returns:
        object: Изображение Pillow в режиме RGB.
    """
    try:
        from PIL import Image, ImageOps
    except ImportError as err:
        raise ValueError("Pillow не установлен") from err

    opened = Image.open(io.BytesIO(data))
    transposed = ImageOps.exif_transpose(opened)
    return transposed if transposed.mode == "RGB" else transposed.convert("RGB")


def _resize(image: object, kind: str) -> object:
    """Уменьшает изображение до длинной стороны вида копии.

    Args:
        image: Изображение Pillow.
        kind: Вид копии из ``VARIANT_SPECS``.

    Returns:
        object: Новое изображение, исходное не меняется.
    """
    from PIL import Image

    max_edge = VARIANT_SPECS[kind][0]
    copy = image.copy()  # type: ignore[attr-defined]
    copy.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
    return copy


def _encode(image: object, kind: str, fmt: str) -> bytes:
    """Кодирует изображение в JPEG или WebP.

    Args:
        image: Изображение Pillow.
        kind: Вид копии из ``VARIANT_SPECS``.
        fmt: ``jpg`` или ``webp``.

    Returns:
        bytes: Байты файла.

    Raises:
        ValueError: Неизвестный формат.
    """
    if fmt not in CONTENT_TYPES:
        raise ValueError(f"Неизвестный формат копии: {fmt}")
    quality = VARIANT_SPECS[kind][1]
    buffer = io.BytesIO()
    if fmt == "webp":
        image.save(  # type: ignore[attr-defined]
            buffer, format="WEBP", quality=quality, method=4
        )
    else:
        image.save(  # type: ignore[attr-defined]
            buffer, format="JPEG", quality=quality, optimize=True, progressive=True
        )
    return buffer.getvalue()


def _source(value: object) -> tuple[str | None, Storage | None]:
    """Выделяет ключ и storage из FieldFile или URL.

    Args:
        value: FieldFile или строка.

    Returns:
        tuple[str | None, Storage | None]: Ключ и хранилище.
    """
    name = getattr(value, "name", None)
    storage = getattr(value, "storage", None)
    if isinstance(name, str) and name and storage is not None:
        return name, storage
    if isinstance(value, str):
        parsed = name_from_media_url(value)
        if parsed:
            return parsed, default_storage
    return None, None


def _read_all(source: _Readable) -> bytes:
    """Читает файл хранилища целиком.

    Args:
        source: Открытый бинарный поток.

    Returns:
        bytes: Содержимое.
    """
    return source.read()


def _put_bytes(storage: Storage, key: str, payload: bytes, fmt: str) -> None:
    """Записывает копию по точному ключу, без случайного суффикса.

    Args:
        storage: Хранилище Django.
        key: Ключ объекта.
        payload: Байты копии.
        fmt: Формат копии, определяет Content-Type.
    """
    bucket = getattr(storage, "bucket", None)
    content_type = CONTENT_TYPES.get(fmt, "application/octet-stream")
    if bucket is not None:
        extra: dict[str, str] = {}
        acl = getattr(settings, "AWS_DEFAULT_ACL", None)
        if acl:
            extra["ACL"] = acl
        bucket.put_object(
            Key=key,
            Body=payload,
            ContentType=content_type,
            CacheControl=CACHE_CONTROL,
            **extra,
        )
        return
    if storage.exists(key):
        storage.delete(key)
    storage.save(key, ContentFile(payload, name=key))


def _set_cache_header(storage: Storage, key: str) -> None:
    """Ставит Cache-Control существующему объекту S3, не меняя байты.

    Args:
        storage: Хранилище. Для локального диска вызов ничего не делает.
        key: Ключ объекта.
    """
    bucket = getattr(storage, "bucket", None)
    if bucket is None:
        return
    head = bucket.meta.client.head_object(Bucket=bucket.name, Key=key)
    content_type = head.get("ContentType") or "application/octet-stream"
    bucket.copy(
        {"Bucket": bucket.name, "Key": key},
        key,
        ExtraArgs={
            "MetadataDirective": "REPLACE",
            "ContentType": content_type,
            "CacheControl": CACHE_CONTROL,
            "ACL": getattr(settings, "AWS_DEFAULT_ACL", None) or "public-read",
        },
    )
