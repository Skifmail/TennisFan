"""Определение адреса клиента за доверенным прокси."""

from __future__ import annotations

from ipaddress import ip_address

from django.http import HttpRequest


def get_proxy_client_ip(request: HttpRequest) -> str | None:
    """Вернуть адрес клиента, который добавил ближайший прокси.

    Берётся последний адрес ``X-Forwarded-For``: его дописывает Traefik, а всё,
    что левее, мог прислать сам клиент.

    Args:
        request (HttpRequest): Текущий HTTP-запрос.

    Returns:
        str | None: Нормализованный IP либо адрес соединения, если заголовка нет
        или последний адрес в нём некорректен.
    """
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "").rsplit(",", 1)[-1].strip()
    try:
        return str(ip_address(forwarded))
    except ValueError:
        return request.META.get("REMOTE_ADDR") or None
