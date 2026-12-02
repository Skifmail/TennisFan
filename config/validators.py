"""
Общие валидаторы и утилиты для изображений.
"""

from __future__ import annotations

import io
from typing import TYPE_CHECKING, Any, BinaryIO, cast

from django.core.exceptions import ValidationError
from django.core.files import File
from django.core.files.base import ContentFile
from django.db import models
from loguru import logger

if TYPE_CHECKING:
    from django.db.models import Model as _ImageModel
else:
    _ImageModel = object

# Лимит размера файла: 500 КБ. Все загружаемые фото сжимаются до этого размера при сохранении.
MAX_IMAGE_SIZE_KB = 500
MAX_IMAGE_SIZE_BYTES = MAX_IMAGE_SIZE_KB * 1024

# Макс. размер загружаемого файла (отклоняем с понятной ошибкой, иначе платформа обрывает запрос).
MAX_IMAGE_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 МБ


def validate_image_max_2mb(value: File[bytes] | None) -> None:
    """
    Валидатор размера изображения (имя сохранено для совместимости).
    Файлы > 10 МБ отклоняются (платформа может обрывать большие загрузки через 5–10 с).
    Файлы до 10 МБ принимаются и при сохранении сжимаются до 500 КБ (CompressImageFieldsMixin).
    """
    if not value:
        return
    if value.size > MAX_IMAGE_UPLOAD_BYTES:
        raise ValidationError(
            f"Изображение не должно превышать 10 МБ (сейчас {value.size // (1024 * 1024)} МБ). "
            "Сожмите фото на устройстве или загрузите файл меньшего размера."
        )


def compress_image_to_max_bytes(
    file_like: bytes | File[bytes] | BinaryIO,
    max_bytes: int = MAX_IMAGE_SIZE_BYTES,
) -> tuple[bytes, str]:
    """
    Сжимает изображение до размера не более max_bytes с минимальной потерей качества.
    Сначала плавно снижает качество JPEG (начиная с 92), при необходимости уменьшает разрешение
    (LANCZOS). Исходники меньше лимита не пережимаются.

    :param file_like: файл или bytes
    :param max_bytes: максимальный размер в байтах
    :return: (bytes, format_ext) — сжатые данные и расширение ('jpg' или 'png')
    :raises ValueError: если изображение не удалось открыть
    """
    try:
        from PIL import Image
    except ImportError as err:
        raise ValueError(
            "Pillow не установлен. Установите: pip install Pillow"
        ) from err

    if not isinstance(file_like, bytes):
        file_like.seek(0)
        data = file_like.read()
    else:
        data = file_like

    img = Image.open(io.BytesIO(data)).copy()
    try:
        from PIL import ImageOps

        img = ImageOps.exif_transpose(img)
    except Exception:
        pass

    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")
        out_ext = "jpg"
        out_format = "JPEG"
    elif img.mode != "RGB":
        img = img.convert("RGB")
        out_ext = "jpg"
        out_format = "JPEG"
    else:
        out_ext = "jpg"
        out_format = "JPEG"

    buf = io.BytesIO()
    quality = 92
    scale = 1.0

    while True:
        buf.seek(0)
        buf.truncate(0)
        if scale < 1.0:
            w, h = img.size
            new_w = max(1, int(w * scale))
            new_h = max(1, int(h * scale))
            resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            resized.save(buf, format=out_format, quality=quality, optimize=True)
        else:
            img.save(buf, format=out_format, quality=quality, optimize=True)

        if buf.tell() <= max_bytes:
            return buf.getvalue(), out_ext
        if quality > 45:
            quality -= 8
            continue
        if scale > 0.35:
            scale *= 0.88
            quality = 88
            continue
        buf.seek(0)
        buf.truncate(0)
        w, h = img.size
        new_w = max(1, int(w * 0.5))
        new_h = max(1, int(h * 0.5))
        img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        img.save(buf, format=out_format, quality=70, optimize=True)
        return buf.getvalue(), out_ext


class CompressImageFieldsMixin(_ImageModel):
    """
    Миксин для моделей с ImageField. При сохранении все загруженные изображения
    размером больше MAX_IMAGE_SIZE_BYTES (500 КБ) автоматически сжимаются до этого лимита.
    """

    @classmethod
    def from_db(
        cls,
        db: str | None,
        field_names: Any,
        values: Any,
        *,
        fetch_mode: str | None = None,
    ) -> Any:
        """Запоминает имена файлов, которые уже лежат в базе.

        Нужно, чтобы распознать загрузку через ``FieldFile.save()``: он ставит
        ``_committed = True`` до ``instance.save()``, и по флагу новизны файл
        отличить от уже сохранённого нельзя. Зато имя файла отличается от
        прочитанного из базы.

        Args:
            db: Подключение к базе.
            field_names: Имена полей в переданном порядке.
            values: Значения полей из базы.
            fetch_mode: Режим загрузки Django; ставится экземпляру вручную,
                потому что django-stubs ещё описывает ``from_db`` без него.

        Returns:
            Any: Экземпляр модели с заполненным ``_db_image_names``.
        """
        instance = super().from_db(db, field_names, values)
        if fetch_mode is not None:
            # django-stubs ещё не знает ModelState.fetch_mode из Django 6.1.
            cast(Any, instance._state).fetch_mode = fetch_mode
        raw = dict(zip(field_names, values, strict=False))
        instance._db_image_names = {
            field.attname: raw[field.attname]
            for field in cls._meta.get_fields()
            if isinstance(field, models.ImageField) and field.attname in raw
        }
        return instance

    def _changed_image_fields(self) -> list[str]:
        """Имена ImageField, для которых нужно обновить уменьшенные копии.

        Свежим считается либо файл, ещё не записанный в хранилище, либо файл,
        чьё имя изменилось относительно базы.

        Returns:
            list[str]: Имена полей.
        """
        db_names = getattr(self, "_db_image_names", {})
        changed: list[str] = []
        for field in self._meta.get_fields():
            if not isinstance(field, models.ImageField):
                continue
            file_obj = getattr(self, field.name, None)
            name = getattr(file_obj, "name", None)
            if not file_obj or not name:
                continue
            if not getattr(file_obj, "_committed", True):
                changed.append(field.name)
            elif db_names.get(field.attname) != name:
                changed.append(field.name)
        return changed

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Сжать новые изображения и сохранить модель через следующий класс MRO."""
        for field in self._meta.get_fields():
            if not isinstance(field, models.ImageField):
                continue
            file_obj = getattr(self, field.name, None)
            if not file_obj or not getattr(file_obj, "size", None):
                continue
            if file_obj.size <= MAX_IMAGE_SIZE_BYTES:
                continue
            try:
                compressed_bytes, ext = compress_image_to_max_bytes(
                    file_obj, MAX_IMAGE_SIZE_BYTES
                )
                name = getattr(file_obj, "name", None) or f"image.{ext}"
                if not name.lower().endswith((".jpg", ".jpeg", ".png")):
                    name = f"{name.rsplit('.', 1)[0] if '.' in name else name}.{ext}"
                new_file = ContentFile(compressed_bytes, name=name)
                setattr(self, field.name, new_file)
                logger.info(
                    "Сжато изображение {}.{}: было {} байт, стало {} байт",
                    self.__class__.__name__,
                    field.name,
                    file_obj.size,
                    len(compressed_bytes),
                )
            except Exception as e:
                logger.warning(
                    "Не удалось сжать изображение {}.{}: {}",
                    self.__class__.__name__,
                    field.name,
                    e,
                )
        fresh_names = self._changed_image_fields()
        super().save(*args, **kwargs)
        self._write_display_variants(fresh_names)
        # После сохранения имена в базе совпадают с текущими, повторно копии
        # не пересобираем на каждом save() модели.
        self._db_image_names = {
            field.attname: getattr(getattr(self, field.name, None), "name", None)
            for field in self._meta.get_fields()
            if isinstance(field, models.ImageField)
        }

    def _write_display_variants(self, field_names: list[str]) -> None:
        """Пишет уменьшенные копии для только что загруженных изображений.

        Args:
            field_names: Имена ImageField, файл которых ещё не был в хранилище.
        """
        if not field_names:
            return
        from apps.core.image_variants import ensure_display_variants

        for field_name in field_names:
            file_obj = getattr(self, field_name, None)
            stored_name = getattr(file_obj, "name", None)
            if not stored_name:
                continue
            try:
                ensure_display_variants(
                    stored_name,
                    storage=getattr(file_obj, "storage", None),
                )
            except Exception as exc:
                logger.warning(
                    "Не удалось записать копии {}.{}: {}",
                    self.__class__.__name__,
                    field_name,
                    exc,
                )
