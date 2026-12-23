"""Middleware записи просмотров страниц и присутствия посетителей."""

from __future__ import annotations

from collections.abc import Callable

from django.http import HttpRequest, HttpResponse
from loguru import logger

from apps.analytics.tracking import record_pageview


class AnalyticsMiddleware:
    """Записывает просмотры HTML-страниц после формирования ответа.

    Любая ошибка аналитики подавляется, чтобы статистика никогда не влияла на
    доступность сайта, но остаётся в логе: иначе сбой выглядел бы как нули.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        """Сохраняет следующий обработчик запроса.

        Args:
            get_response: Следующий middleware или view.
        """
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        """Обрабатывает запрос и записывает просмотр после ответа.

        Args:
            request: Текущий HTTP-запрос.

        Returns:
            HttpResponse: Ответ приложения без изменений, кроме cookie посетителя.
        """
        response = self.get_response(request)
        try:
            record_pageview(request, response)
        except Exception as exc:  # noqa: BLE001 - аналитика не должна ломать ответ
            logger.warning("Analytics: просмотр не записан: {}", exc)
        return response
