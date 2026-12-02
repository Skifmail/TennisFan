"""Уменьшенные копии изображений и gzip HTML."""

import io
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.http import HttpResponse
from django.middleware.gzip import GZipMiddleware
from django.template import Context, Template
from django.test import RequestFactory, SimpleTestCase, override_settings
from PIL import Image

from apps.core.image_variants import (
    ensure_display_variants,
    name_from_media_url,
    original_url,
    render_variant,
    variant_key,
    variant_url,
)
from apps.core.templatetags.media_tags import media_img, media_variant


class GzipHtmlTests(SimpleTestCase):
    """Динамический HTML сжимается, если клиент просит gzip."""

    def test_middleware_is_after_whitenoise(self) -> None:
        middleware = settings.MIDDLEWARE
        self.assertLess(
            middleware.index("whitenoise.middleware.WhiteNoiseMiddleware"),
            middleware.index("django.middleware.gzip.GZipMiddleware"),
        )

    def test_long_html_is_gzipped(self) -> None:
        middleware = GZipMiddleware(
            lambda request: HttpResponse("x" * 800, content_type="text/html")
        )
        request = RequestFactory().get("/", HTTP_ACCEPT_ENCODING="gzip")
        response = middleware(request)
        self.assertEqual(response["Content-Encoding"], "gzip")
        self.assertLess(len(response.content), 800)


class ImageVariantTests(SimpleTestCase):
    """Копия карточки меньше исходника и не шире заданной стороны."""

    def test_card_variant_shrinks_large_jpeg(self) -> None:
        image = Image.new("RGB", (1800, 1200), (30, 60, 90))
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=95)
        original = buffer.getvalue()
        card = render_variant(original, "card")
        avatar = render_variant(original, "avatar")
        card_image = Image.open(io.BytesIO(card))
        avatar_image = Image.open(io.BytesIO(avatar))
        self.assertLess(len(card), len(original))
        self.assertLessEqual(max(card_image.size), 640)
        self.assertLessEqual(max(avatar_image.size), 160)

    def test_variant_key_is_stable(self) -> None:
        self.assertEqual(
            variant_key("tournaments/example.jpg", "card"),
            variant_key("tournaments/example.jpg", "card"),
        )
        self.assertTrue(
            variant_key("tournaments/example.jpg", "card").startswith("variants/card/")
        )

    @override_settings(MEDIA_URL="https://cdn.example/bucket/")
    def test_media_url_maps_to_variant(self) -> None:
        source = "https://cdn.example/bucket/avatars/player.jpg"
        self.assertEqual(name_from_media_url(source), "avatars/player.jpg")
        result = media_variant(source, "avatar")
        self.assertIn("variants/avatar/", result)
        self.assertTrue(result.endswith(".webp"))

    def test_variant_key_has_format_extension(self) -> None:
        jpeg = variant_key("tournaments/example.jpg", "card", "jpg")
        webp = variant_key("tournaments/example.jpg", "card", "webp")
        self.assertTrue(jpeg.endswith(".jpg"))
        self.assertTrue(webp.endswith(".webp"))
        self.assertEqual(jpeg[:-4], webp[:-5])

    def test_webp_variant_is_lighter_than_jpeg(self) -> None:
        image = Image.new("RGB", (1200, 900), (120, 40, 60))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        data = buffer.getvalue()
        webp = render_variant(data, "card", "webp")
        jpeg = render_variant(data, "card", "jpg")
        self.assertEqual(Image.open(io.BytesIO(webp)).format, "WEBP")
        self.assertLessEqual(max(Image.open(io.BytesIO(webp)).size), 640)
        self.assertLess(len(webp), len(jpeg))

    def test_empty_file_value_returns_empty_string(self) -> None:
        """Пустой ImageField не роняет рендер страницы."""

        class _EmptyFile:
            name = ""
            storage = None

            @property
            def url(self) -> str:
                raise ValueError("нет файла")

        self.assertEqual(variant_url(_EmptyFile(), "avatar"), "")
        self.assertEqual(original_url(_EmptyFile()), "")

    def test_unknown_kind_is_rejected(self) -> None:
        image = Image.new("RGB", (20, 20), (0, 0, 0))
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG")
        with self.assertRaises(ValueError):
            render_variant(buffer.getvalue(), "unknown")

    def test_unknown_url_stays_unchanged(self) -> None:
        self.assertEqual(
            variant_url("https://example.com/logo.png", "card"),
            "https://example.com/logo.png",
        )

    def test_storage_write_creates_all_kinds_and_formats(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="img-variants-"))
        storage = FileSystemStorage(location=str(root))
        image = Image.new("RGB", (900, 700), (10, 20, 30))
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=90)
        storage.save("photos/big.jpg", ContentFile(buffer.getvalue()))
        written = ensure_display_variants("photos/big.jpg", storage=storage)
        expected = [
            variant_key("photos/big.jpg", kind, fmt)
            for kind in ("avatar", "thumb", "card", "gallery")
            for fmt in ("webp", "jpg")
        ]
        self.assertEqual(sorted(written), sorted(expected))
        for key in written:
            self.assertTrue(storage.exists(key))

    def test_second_run_does_not_rewrite_existing_variants(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="img-variants-"))
        storage = FileSystemStorage(location=str(root))
        image = Image.new("RGB", (900, 700), (10, 20, 30))
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=90)
        storage.save("photos/big.jpg", ContentFile(buffer.getvalue()))
        ensure_display_variants("photos/big.jpg", storage=storage)
        self.assertEqual(ensure_display_variants("photos/big.jpg", storage=storage), [])
        forced = ensure_display_variants("photos/big.jpg", storage=storage, force=True)
        self.assertEqual(len(forced), 8)

    @override_settings(MEDIA_URL="https://cdn.example/bucket/")
    def test_media_img_builds_fallback_chain(self) -> None:
        source = "https://cdn.example/bucket/avatars/player.jpg"
        context = media_img(source, "avatar")
        self.assertTrue(str(context["src"]).endswith(".webp"))
        jpeg, original = str(context["fallback"]).split("|")
        self.assertTrue(jpeg.endswith(".jpg"))
        self.assertEqual(original, source)
        self.assertEqual(context["full"], source)

    @override_settings(MEDIA_URL="https://cdn.example/bucket/")
    def test_media_img_template_renders_fallback_markup(self) -> None:
        """Шаблон тега выводит WebP, цепочку запасных адресов и ленивую загрузку."""
        source = "https://cdn.example/bucket/courts/kort.jpg"
        template = Template(
            "{% load media_tags %}"
            '{% media_img value "thumb" alt="Корт" width="400" height="250" %}'
        )
        rendered = template.render(Context({"value": source}))

        self.assertIn("/variants/thumb/", rendered)
        self.assertIn('.webp"', rendered)
        self.assertIn("data-fallback=", rendered)
        self.assertIn(f"|{source}", rendered)
        self.assertIn('loading="lazy"', rendered)
        self.assertIn('width="400"', rendered)
        self.assertIn('height="250"', rendered)

    def test_media_img_passes_external_url_through(self) -> None:
        context = media_img("https://other.example/photo.png", "card")
        self.assertEqual(context["src"], "https://other.example/photo.png")
        self.assertEqual(context["fallback"], "")


class AvatarIncludeTests(SimpleTestCase):
    """Аватар в шаблонах рендерится уменьшенной копией, а не оригиналом."""

    @override_settings(MEDIA_URL="https://cdn.example/bucket/")
    def test_avatar_without_url_variable_renders_variant(self) -> None:
        """Регрессия: include с одним ``avatar`` падал на поиске ``url``.

        ``{% with image=avatar|default:url %}`` подставлял отсутствующую
        переменную как аргумент фильтра, а Django в этом случае поднимает
        ``VariableDoesNotExist``. В тестах это не проявлялось, потому что
        у тестовых игроков нет аватаров, а на проде страницы отдавали 500.
        """
        rendered = Template(
            "{% include 'includes/avatar.html' with avatar=value %}"
        ).render(Context({"value": "https://cdn.example/bucket/avatars/player.jpg"}))

        self.assertIn("/variants/avatar/", rendered)
        self.assertIn(".webp", rendered)
        self.assertIn('class="player-avatar"', rendered)

    @override_settings(MEDIA_URL="https://cdn.example/bucket/")
    def test_url_only_renders_variant_with_size_modifier(self) -> None:
        """Ветка ``url`` тоже отдаёт копию и добавляет модификатор размера."""
        rendered = Template(
            "{% include 'includes/avatar.html' with url=value size='sm' %}"
        ).render(Context({"value": "https://cdn.example/bucket/avatars/player.jpg"}))

        self.assertIn("/variants/avatar/", rendered)
        self.assertIn("avatar--sm", rendered)

    def test_empty_avatar_renders_placeholder(self) -> None:
        """Без фото выводится заглушка с ленивой загрузкой."""
        rendered = Template(
            "{% include 'includes/avatar.html' with avatar=none %}"
        ).render(Context({}))

        self.assertIn("avatar_placeholder.png", rendered)
        self.assertIn('loading="lazy"', rendered)
