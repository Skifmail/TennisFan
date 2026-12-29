"""Интеграционные проверки заголовка CSP на страницах сайта."""

from __future__ import annotations

import re

import pytest
from django.test import Client
from django.urls import reverse

pytestmark = pytest.mark.django_db


def _nonce_from_csp(response) -> str:
    """Извлекает nonce из заголовка Content-Security-Policy.

    Args:
        response: Ответ Django.

    Returns:
        Значение nonce или пустая строка.
    """
    header = response.headers.get("Content-Security-Policy", "")
    match = re.search(r"'nonce-([^']+)'", header)
    return match.group(1) if match else ""


def test_home_page_sets_csp_with_matching_nonce(client: Client) -> None:
    """HTML-страница получает CSP, а встроенные скрипты — тот же nonce."""
    response = client.get(reverse("home"), secure=True)

    assert response.status_code == 200
    nonce = _nonce_from_csp(response)
    assert nonce
    html = response.content.decode()
    assert f'nonce="{nonce}"' in html
    assert "object-src 'none'" in response["Content-Security-Policy"]


def test_special_page_keeps_own_csp(client: Client) -> None:
    """Страница с собственным строгим CSP не получает второй заголовок."""
    response = client.get(
        reverse("camps:attendance_guest", kwargs={"token": "invalid-token"}),
        secure=True,
    )

    assert response.status_code == 410
    header = response.headers.get("Content-Security-Policy", "")
    assert "nonce-" not in header
    assert header.startswith("default-src 'self'")
