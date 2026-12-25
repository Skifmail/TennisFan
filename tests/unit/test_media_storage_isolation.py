"""Тесты не должны сохранять файлы в рабочее хранилище и папку проекта."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import gettempdir
from typing import Any, Final

import pytest
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage

ROOT: Final = Path(__file__).resolve().parents[2]
LOCAL_BACKEND: Final = "django.core.files.storage.FileSystemStorage"
S3_BACKEND: Final = "storages.backends.s3boto3.S3Boto3Storage"
SETTINGS_TIMEOUT_SECONDS: Final = 30

#: Настройки читаются в отдельном процессе так, будто его запустили этой командой.
PROBE: Final = """
import json, sys
argv, needs_pytest = json.loads(sys.argv[1])
if needs_pytest:
    import pytest
sys.argv = argv
from config import settings
print(json.dumps({
    "backend": settings.STORAGES["default"]["BACKEND"],
    "media_root": str(getattr(settings, "MEDIA_ROOT", "")),
    "media_url": settings.MEDIA_URL,
}))
"""


def read_settings(argv: list[str], *, needs_pytest: bool) -> dict[str, Any]:
    """Прочитать настройки хранилища при включённом S3.

    Args:
        argv: Аргументы командной строки проверяемого запуска.
        needs_pytest: Загружен ли pytest в этом процессе.

    Returns:
        dict[str, Any]: Хранилище, папка и адрес медиа.
    """
    result = subprocess.run(  # noqa: S603 - команда собрана из констант теста
        [sys.executable, "-c", PROBE, json.dumps([argv, needs_pytest])],
        cwd=ROOT,
        env={
            **os.environ,
            "DEBUG": "False",
            "USE_S3": "True",
            "S3_ACCESS_KEY": "test",
            "S3_SECRET_KEY": "test",
            "S3_BUCKET_NAME": "test-bucket",
            "S3_ENDPOINT_URL": "http://127.0.0.1:9",
            "S3_CUSTOM_DOMAIN": "",
            "SECRET_KEY": "test-secret-key",
        },
        capture_output=True,
        text=True,
        timeout=SETTINGS_TIMEOUT_SECONDS,
        check=True,
    )
    return dict(json.loads(result.stdout.splitlines()[-1]))


@pytest.mark.parametrize(
    ("argv", "needs_pytest"),
    [
        (["venv/bin/pytest", "tests/"], True),
        (["venv/lib/pytest/__main__.py", "tests/"], True),
        (["-c", "tests/"], True),
        (["manage.py", "test", "tests"], False),
    ],
    ids=["pytest", "python -m pytest", "pytest из кода", "manage.py test"],
)
def test_any_test_run_uses_temporary_folder_even_with_s3(
    argv: list[str], needs_pytest: bool
) -> None:
    """Любой запуск тестов пишет во временную папку и убирает её за собой."""
    values = read_settings(argv, needs_pytest=needs_pytest)

    assert values["backend"] == LOCAL_BACKEND
    assert values["media_url"] == "/media/"
    media_root = Path(values["media_root"])
    assert media_root.is_relative_to(gettempdir())
    assert not media_root.exists()


def test_site_keeps_using_s3() -> None:
    """Сам сайт по-прежнему хранит файлы в S3."""
    values = read_settings(["/usr/bin/gunicorn", "config.wsgi"], needs_pytest=False)

    assert values["backend"] == S3_BACKEND
    assert values["media_url"] == "http://127.0.0.1:9/test-bucket/"


def test_file_saved_in_test_stays_in_temporary_folder() -> None:
    """Файл из теста не попадает ни в S3, ни в папку media проекта."""
    assert settings.STORAGES["default"]["BACKEND"] == LOCAL_BACKEND

    name = default_storage.save("isolation/check.txt", ContentFile(b"test"))

    saved = Path(default_storage.path(name))
    assert saved.is_relative_to(gettempdir())
    assert not saved.is_relative_to(ROOT)
