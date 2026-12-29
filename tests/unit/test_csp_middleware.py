"""Тесты middleware Content-Security-Policy и передачи nonce в шаблоны."""

from __future__ import annotations

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from apps.core.context_processors import csp_nonce
from apps.core.csp import build_csp_policy
from apps.core.middleware import ContentSecurityPolicyMiddleware


class ContentSecurityPolicyMiddlewareTestCase(SimpleTestCase):
    """Middleware выставляет CSP с nonce и не перетирает готовый заголовок."""

    def setUp(self) -> None:
        self.factory = RequestFactory()

    def test_response_gets_csp_and_nonce(self) -> None:
        request = self.factory.get("/")
        seen: list[str] = []

        def get_response(current_request) -> HttpResponse:
            seen.append(current_request.csp_nonce)
            return HttpResponse("ok")

        middleware = ContentSecurityPolicyMiddleware(get_response)
        response = middleware(request)

        self.assertEqual(len(seen), 1)
        self.assertEqual(csp_nonce(request), {"csp_nonce": seen[0]})
        self.assertIn(f"'nonce-{seen[0]}'", response["Content-Security-Policy"])
        self.assertIn("object-src 'none'", response["Content-Security-Policy"])

    def test_existing_csp_is_not_overwritten(self) -> None:
        def get_response(request) -> HttpResponse:
            response = HttpResponse("ok")
            response["Content-Security-Policy"] = "default-src 'none'"
            return response

        middleware = ContentSecurityPolicyMiddleware(get_response)
        response = middleware(self.factory.get("/"))

        self.assertEqual(response["Content-Security-Policy"], "default-src 'none'")

    @override_settings(MEDIA_URL="https://cdn.example.test/media/")
    def test_media_origin_is_added_to_policy(self) -> None:
        policy = build_csp_policy("abc")

        self.assertIn("https://cdn.example.test", policy)

    def test_context_processor_exposes_nonce(self) -> None:
        request = self.factory.get("/")
        request.csp_nonce = "test-nonce"

        self.assertEqual(csp_nonce(request), {"csp_nonce": "test-nonce"})
        self.assertEqual(csp_nonce(self.factory.get("/")), {"csp_nonce": ""})
