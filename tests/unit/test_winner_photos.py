"""Тесты победных фотографий и музыкального сопровождения в галереях."""

from __future__ import annotations

import io
from datetime import date

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from apps.clubs.models import Club, ClubMember, ClubMemberRole, ClubMemberStatus
from apps.content.models import Gallery, Photo
from apps.core.winner_photos import caption_indicates_winner
from apps.tournaments.models import Tournament, TournamentPhoto
from apps.users.models import Player, User


def _make_test_image(
    name: str = "winner.jpg", size: tuple[int, int] = (640, 480)
) -> SimpleUploadedFile:
    """Создать минимальное JPEG-изображение для тестов."""
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", size, color=(200, 170, 50)).save(buffer, format="JPEG", quality=85)
    buffer.seek(0)
    return SimpleUploadedFile(name, buffer.read(), content_type="image/jpeg")


class WinnerCaptionDetectionTestCase(TestCase):
    """Проверка автоматического определения победных подписей."""

    def test_detects_winner_captions_and_emojis(self) -> None:
        """Распознаются места, медали, награждения, победители и эмодзи."""
        positives = [
            "🎉 Поздравляем Анну с первым местом! 🎉 Это потрясающий результат!",
            "1 место в одиночном разряде",
            "2-е место турнира",
            "Заняла 3 место",
            "Победители многодневного турнира Воскресенск",
            "Победительница турнира",
            "Наши чемпионы!",
            "Призёры весеннего этапа",
            "Торжественное награждение участников",
            "Девчонки с медалями после финала",
            "Фото с кубком",
            "Анна 🏆",
            "Золото 🥇",
        ]
        for text in positives:
            with self.subTest(text=text):
                self.assertTrue(caption_indicates_winner(text))

    def test_ignores_neutral_match_captions(self) -> None:
        """Обычные игровые подписи и слово «Кубок» в названии турнира не дают ложных срабатываний."""
        negatives = [
            None,
            "",
            "   ",
            "Разминка на центральном корте",
            "Матч 2 тура на Кубке Воскресенска",
            "Розыгрыш на задней линии",
            "Участники перед началом матчей",
        ]
        for text in negatives:
            with self.subTest(text=text):
                self.assertFalse(caption_indicates_winner(text))


@override_settings(
    STORAGES={
        "default": {
            "BACKEND": "django.core.files.storage.InMemoryStorage",
        },
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }
)
class WinnerPhotoFlowTestCase(TestCase):
    """Проверка сохранения, переключения и рендеринга победных фото."""

    def setUp(self) -> None:
        self.club = Club.objects.create(
            name="Клуб Воскресенск",
            slug="club-voskresensk",
            city="Воскресенск",
            address="ул. Фединская, 1",
            email="club@test.local",
            admin_name="Организатор",
        )
        self.tournament = Tournament.objects.create(
            name="Многодневный турнир Воскресенск",
            slug="mnogodnevnyj-turnir-voskresensk-test",
            city="Воскресенск",
            start_date=date.today(),
            format="round_robin",
            club=self.club,
        )

        self.staff_user = User.objects.create_user(
            email="owner@test.local",
            password="testpass123",
            is_staff=True,
        )
        Player.objects.create(user=self.staff_user)

        self.club_admin_user = User.objects.create_user(
            email="clubadmin@test.local",
            password="testpass123",
        )
        Player.objects.create(user=self.club_admin_user)
        ClubMember.objects.create(
            club=self.club,
            user=self.club_admin_user,
            role=ClubMemberRole.ADMIN,
            status=ClubMemberStatus.ACTIVE,
        )

        self.participant_user = User.objects.create_user(
            email="anna@test.local",
            password="testpass123",
        )
        self.participant = Player.objects.create(user=self.participant_user)
        self.tournament.participants.add(self.participant)

        self.stranger_user = User.objects.create_user(
            email="stranger@test.local",
            password="testpass123",
        )
        Player.objects.create(user=self.stranger_user)

    def test_auto_marks_winner_on_create_and_allows_manual_uncheck(self) -> None:
        """При создании фото с победной подписью флаг включается, но вручную его можно снять."""
        photo = TournamentPhoto.objects.create(
            tournament=self.tournament,
            image=_make_test_image("anna.jpg"),
            caption="Поздравляем Анну с первым местом!",
            uploaded_by=self.participant,
        )
        self.assertTrue(photo.is_winner_photo)

        photo.is_winner_photo = False
        photo.save(update_fields=["is_winner_photo"])
        photo.refresh_from_db()
        self.assertFalse(photo.is_winner_photo)

    def test_upload_with_explicit_winner_checkbox_without_caption(self) -> None:
        """Участник может отметить победное фото чекбоксом даже без подписи."""
        client = Client()
        client.force_login(self.participant_user)
        response = client.post(
            reverse("tournament_photo_upload", kwargs={"slug": self.tournament.slug}),
            data={
                "image": _make_test_image("medal_no_caption.jpg"),
                "caption": "",
                "is_winner_photo": "1",
            },
            secure=True,
        )
        self.assertEqual(response.status_code, 302)
        photo = TournamentPhoto.objects.get(tournament=self.tournament)
        self.assertTrue(photo.is_winner_photo)

    def test_toggle_winner_permissions_and_ajax_response(self) -> None:
        """Владелец платформы, админ клуба и автор фото могут переключать флаг, посторонний — нет."""
        photo = TournamentPhoto.objects.create(
            tournament=self.tournament,
            image=_make_test_image("podium.jpg"),
            uploaded_by=self.participant,
        )
        self.assertFalse(photo.is_winner_photo)
        toggle_url = reverse(
            "tournament_photo_toggle_winner",
            kwargs={"slug": self.tournament.slug, "pk": photo.pk},
        )

        # Посторонний игрок получает 403
        stranger_client = Client()
        stranger_client.force_login(self.stranger_user)
        forbidden_resp = stranger_client.post(toggle_url, secure=True)
        self.assertEqual(forbidden_resp.status_code, 403)
        photo.refresh_from_db()
        self.assertFalse(photo.is_winner_photo)

        # Владелец платформы (is_staff, даже не состоящий в клубе) включает отметку по AJAX
        staff_client = Client()
        staff_client.force_login(self.staff_user)
        ajax_resp = staff_client.post(
            toggle_url,
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            secure=True,
        )
        self.assertEqual(ajax_resp.status_code, 200)
        self.assertEqual(
            ajax_resp.json(),
            {"ok": True, "photo_id": photo.pk, "is_winner_photo": True},
        )
        photo.refresh_from_db()
        self.assertTrue(photo.is_winner_photo)

        # Админ клуба тоже может переключить обратно
        club_client = Client()
        club_client.force_login(self.club_admin_user)
        club_resp = club_client.post(
            toggle_url,
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            secure=True,
        )
        self.assertEqual(club_resp.status_code, 200)
        self.assertFalse(club_resp.json()["is_winner_photo"])

        # Автор собственного фото может снова включить отметку
        author_client = Client()
        author_client.force_login(self.participant_user)
        author_resp = author_client.post(toggle_url, secure=True)
        self.assertEqual(author_resp.status_code, 302)
        photo.refresh_from_db()
        self.assertTrue(photo.is_winner_photo)

    def test_templates_render_winner_attributes_and_manual_gallery_toggle(self) -> None:
        """Атрибут data-lightbox-winner рендерится в турнире, автогалерее и обычной галерее."""
        winner_photo = TournamentPhoto.objects.create(
            tournament=self.tournament,
            image=_make_test_image("win.jpg"),
            is_winner_photo=True,
        )
        regular_photo = TournamentPhoto.objects.create(
            tournament=self.tournament,
            image=_make_test_image("court.jpg"),
            is_winner_photo=False,
        )
        self.assertTrue(winner_photo.is_winner_photo)
        self.assertFalse(regular_photo.is_winner_photo)

        guest_client = Client()
        detail_resp = guest_client.get(
            reverse("tournament_detail", kwargs={"slug": self.tournament.slug}),
            secure=True,
        )
        self.assertEqual(detail_resp.status_code, 200)
        detail_html = detail_resp.content.decode("utf-8")
        self.assertIn('data-lightbox-winner="1"', detail_html)
        self.assertIn("winner_fanfare.mp3", detail_html)
        self.assertIn("photo-winner-badge", detail_html)
        self.assertNotIn("data-winner-toggle-form", detail_html)

        t_gallery_resp = guest_client.get(
            reverse("tournament_gallery_detail", kwargs={"slug": self.tournament.slug}),
            secure=True,
        )
        self.assertEqual(t_gallery_resp.status_code, 200)
        self.assertIn(
            'data-lightbox-winner="1"', t_gallery_resp.content.decode("utf-8")
        )

        # Обычная ручная галерея content.Gallery + content.Photo
        gallery = Gallery.objects.create(
            title="Награждение сезона",
            slug="nagrazhdenie-sezona",
            is_published=True,
        )
        g_photo = Photo.objects.create(
            gallery=gallery,
            image=_make_test_image("season_cup.jpg"),
            caption="Победители сезона!",
        )
        self.assertTrue(g_photo.is_winner_photo)

        g_resp = guest_client.get(
            reverse("gallery_detail", kwargs={"slug": gallery.slug}),
            secure=True,
        )
        self.assertEqual(g_resp.status_code, 200)
        self.assertIn('data-lightbox-winner="1"', g_resp.content.decode("utf-8"))

        # Staff может переключить победный флаг в ручной галерее, обычный игрок — нет
        g_toggle_url = reverse(
            "gallery_photo_toggle_winner",
            kwargs={"slug": gallery.slug, "pk": g_photo.pk},
        )
        stranger_client = Client()
        stranger_client.force_login(self.stranger_user)
        self.assertEqual(
            stranger_client.post(g_toggle_url, secure=True).status_code, 403
        )

        staff_client = Client()
        staff_client.force_login(self.staff_user)
        staff_toggle = staff_client.post(
            g_toggle_url,
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            secure=True,
        )
        self.assertEqual(staff_toggle.status_code, 200)
        self.assertFalse(staff_toggle.json()["is_winner_photo"])
