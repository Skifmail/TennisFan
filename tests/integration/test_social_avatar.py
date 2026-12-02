"""Социальный аватар импортируется вместе с уменьшенными копиями."""

from __future__ import annotations

from collections.abc import Iterator
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import override_settings
from PIL import Image

from apps.core.image_variants import VARIANT_SPECS, variant_key
from apps.users.models import Player
from apps.users.social_avatar import import_social_avatar

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def image_storage(tmp_path: Path) -> Iterator[None]:
    """Изолировать оригиналы и копии от рабочего хранилища изображений."""
    with override_settings(
        MEDIA_ROOT=str(tmp_path),
        STORAGES={
            "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
            "staticfiles": {
                "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
            },
        },
    ):
        yield


def _image_bytes() -> bytes:
    """Настоящее изображение, чтобы ресайз работал по-настоящему."""
    image = Image.new("RGB", (900, 700), "navy")
    with BytesIO() as buffer:
        image.save(buffer, format="JPEG")
        return buffer.getvalue()


def test_social_avatar_import_creates_display_variants() -> None:
    """Регрессия: FieldFile.save() не должен обходить генерацию копий.

    Раньше аватар из VK/Яндекса сохранялся через ``player.avatar.save()``,
    флаг ``_committed`` уже был выставлен, и копии не создавались. В списках
    такие игроки отдавались ссылкой на несуществующий файл и получали 403.
    """
    user = get_user_model().objects.create_user(email="social-avatar@test.local")
    player = Player.objects.create(user=user)

    with patch(
        "apps.users.social_avatar.download_avatar",
        return_value=ContentFile(_image_bytes(), name="social-avatar.jpg"),
    ):
        assert import_social_avatar(player.pk, "vk", "https://vk.example/photo.jpg")

    player.refresh_from_db()
    name = player.avatar.name
    assert name and "social-vk" in name
    for kind in VARIANT_SPECS:
        for fmt in ("jpg", "webp"):
            assert player.avatar.storage.exists(
                variant_key(name, kind, fmt)
            ), f"нет копии {kind}/{fmt}"


def test_existing_avatar_is_not_replaced() -> None:
    """Повторный импорт не затирает фото, которое игрок уже загрузил сам."""
    user = get_user_model().objects.create_user(email="social-existing@test.local")
    player = Player.objects.create(user=user)
    player.avatar.save("own-photo.jpg", ContentFile(_image_bytes()), save=True)
    original_name = player.avatar.name

    with patch(
        "apps.users.social_avatar.download_avatar",
        return_value=ContentFile(_image_bytes(), name="social-avatar.jpg"),
    ):
        assert import_social_avatar(
            player.pk, "yandex", "https://yandex.example/photo.jpg"
        )

    player.refresh_from_db()
    assert player.avatar.name == original_name
