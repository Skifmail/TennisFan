"""Интеграционные тесты международной регистрации, профиля и автодополнения городов."""

from __future__ import annotations

from datetime import date

from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.users.models import Player, User


def _birth_date_adult() -> str:
    """Вернуть корректную дату рождения совершеннолетнего игрока."""
    today = timezone.localdate()
    return date(today.year - 24, 6, 15).isoformat()


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    TELEGRAM_BOT_TOKEN="",
    TELEGRAM_ADMIN_CHAT_ID="",
    TELEGRAM_ADMIN_CHAT_IDS=[],
)
class InternationalSupportIntegrationTestCase(TestCase):
    """Сквозная проверка выбора страны, синхронизации телефона, городов и профиля."""

    def setUp(self) -> None:
        cache.clear()
        self.client = Client()

    def test_registration_page_renders_country_selector_above_city(self) -> None:
        """На странице регистрации поле «Страна» расположено над «Населённый пункт» и по умолчанию выбрана РФ."""
        response = self.client.get(reverse("auth"), secure=True)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode("utf-8")

        country_pos = html.find('id="field-country"')
        city_pos = html.find('id="field-city"')
        self.assertGreater(country_pos, 0)
        self.assertGreater(city_pos, country_pos)
        self.assertIn('class="form-control js-country-select"', html)
        self.assertIn('data-sync-phone="#id_phone"', html)
        self.assertIn('<option value="RU" selected>Российская Федерация</option>', html)
        self.assertIn("js/country_select.js", html)
        self.assertIn("js/phone_input.js", html)
        self.assertIn("js/city_autocomplete.js", html)

    def test_international_registration_and_profile_flag_display(self) -> None:
        """Игрок из другой страны регистрируется, а в профиле видны страна с флагом и город."""
        response = self.client.post(
            reverse("auth"),
            data={
                "form_type": "register",
                "first_name": "Дамир",
                "last_name": "Ахметов",
                "email": "almaty-player@test.local",
                "country": "KZ",
                "city": "Алматы",
                "phone": "701 123-45-67",
                "birth_date": _birth_date_adult(),
                "ntrp_level": "4.00",
                "password": "StrongPass123!",
                "password_confirm": "StrongPass123!",
                "agree_legal": "on",
                "agree_terms": "on",
            },
            secure=True,
        )
        self.assertEqual(response.status_code, 302)

        user = User.objects.get(email="almaty-player@test.local")
        player = Player.objects.get(user=user)
        self.assertEqual(player.country, "KZ")
        self.assertEqual(player.city, "Алматы")
        self.assertEqual(user.phone, "+77011234567")

        profile_resp = self.client.get(
            reverse("profile", kwargs={"pk": player.pk}), secure=True
        )
        self.assertEqual(profile_resp.status_code, 200)
        profile_html = profile_resp.content.decode("utf-8")
        self.assertIn("<strong>Страна</strong>", profile_html)
        self.assertIn("iti__flag iti__kz", profile_html)
        self.assertIn("Казахстан", profile_html)
        self.assertIn("<strong>Населённый пункт</strong>", profile_html)
        self.assertIn("Алматы", profile_html)

    def test_default_russian_profile_displays_russian_federation_with_flag(
        self,
    ) -> None:
        """Профиль игрока по умолчанию отображает «Российская Федерация» и флаг РФ."""
        user = User.objects.create_user(
            email="ru-default@test.local",
            password="StrongPass123!",
            first_name="Илья",
            last_name="Смирнов",
        )
        player = Player.objects.create(user=user, city="Казань", is_verified=True)
        self.client.force_login(user)

        resp = self.client.get(
            reverse("profile", kwargs={"pk": player.pk}), secure=True
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("iti__flag iti__ru", html)
        self.assertIn("Российская Федерация", html)
        self.assertIn("Казань", html)

    def test_profile_edit_renders_and_updates_country(self) -> None:
        """Страница редактирования профиля позволяет изменить страну и населённый пункт."""
        user = User.objects.create_user(
            email="edit-country@test.local",
            password="StrongPass123!",
            first_name="Анна",
            last_name="Ковалева",
            phone="+79991112233",
        )
        player = Player.objects.create(user=user, city="Москва")
        self.client.force_login(user)

        get_resp = self.client.get(reverse("profile_edit"), secure=True)
        self.assertEqual(get_resp.status_code, 200)
        edit_html = get_resp.content.decode("utf-8")
        self.assertLess(
            edit_html.find('id="id_country"'), edit_html.find('id="id_city"')
        )

        post_resp = self.client.post(
            reverse("profile_edit"),
            data={
                "first_name": "Анна",
                "last_name": "Ковалева",
                "email": "edit-country@test.local",
                "phone": "+79991112233",
                "country": "CY",
                "city": "Лимассол",
                "birth_date": "1996-04-12",
                "gender": "",
                "forehand": "",
                "bio": "",
                "telegram": "",
                "whatsapp": "",
                "max_contact": "",
            },
            secure=True,
        )
        self.assertEqual(post_resp.status_code, 302)
        player.refresh_from_db()
        self.assertEqual(player.country, "CY")
        self.assertEqual(player.city, "Лимассол")

    def test_api_cities_supports_international_queries_with_and_without_country(
        self,
    ) -> None:
        """Эндпоинт /api/cities/ возвращает зарубежные города и с фильтром country, и без него."""
        by_resp = self.client.get(
            reverse("api_cities"), {"q": "Мин", "country": "BY"}, secure=True
        )
        self.assertEqual(by_resp.status_code, 200)
        by_items = by_resp.json()
        self.assertTrue(by_items)
        self.assertEqual(by_items[0]["value"], "Минск")
        self.assertEqual(by_items[0]["region"], "Беларусь")

        global_resp = self.client.get(reverse("api_cities"), {"q": "Алма"}, secure=True)
        self.assertEqual(global_resp.status_code, 200)
        global_values = [item["value"] for item in global_resp.json()]
        self.assertIn("Алматы", global_values)

    def test_chat_standalone_layout_includes_city_autocomplete(self) -> None:
        """Отдельный шаблон городских чатов также подключает js/city_autocomplete.js."""
        user = User.objects.create_user(
            email="chat-user@test.local",
            password="StrongPass123!",
            first_name="Олег",
            last_name="Чатов",
        )
        Player.objects.create(user=user, city="Москва")
        self.client.force_login(user)

        chat_resp = self.client.get(reverse("chat:index"), secure=True)
        self.assertEqual(chat_resp.status_code, 200)
        self.assertContains(chat_resp, "js/city_autocomplete.js")
