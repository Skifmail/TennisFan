"""Правила рейтинга: порядок при равном балле и бережное обновление текста."""

from __future__ import annotations

from importlib import import_module

from django.apps import apps as django_apps
from django.test import TestCase
from django.urls import reverse

from apps.content.models import RulesSection
from apps.content.rules_defaults import get_default_rules_body
from tests.support.factories import make_player

migration = import_module("apps.content.migrations.0037_ranking_tie_rules")


class RankingRulesTests(TestCase):
    """Участник может прочитать, почему при равном балле он выше или ниже."""

    def _update(self, slug: str, body: str) -> str:
        """Записать текст раздела, прогнать миграцию и вернуть результат."""
        RulesSection.objects.update_or_create(
            slug=slug, defaults={"title": slug, "body": body}
        )
        migration.update_ranking_rules(django_apps, None)
        return str(RulesSection.objects.get(slug=slug).body)

    def test_rules_page_explains_ties(self) -> None:
        """На странице правил описаны все ступени и ручная поправка."""
        self.client.force_login(make_player(email_suffix="reader").user)

        response = self.client.get(reverse("rules"), secure=True)

        for text in (
            "При равном балле",
            "Кубки за призовые места",
            "Дата регистрации",
            "поправк",
        ):
            with self.subTest(text=text):
                self.assertContains(response, text)
        self.assertNotContains(response, "Стаж на платформе")

    def test_rating_page_explains_ties_to_everyone(self) -> None:
        """Порядок виден и гостю, а ссылка — вошедшим: гостю раздел закрыт."""
        link = f"{reverse('rules')}#rating-rules"

        guest = self.client.get(reverse("rating"), secure=True)
        self.assertContains(guest, "больше кубков за первые места")
        self.assertContains(guest, "решают процент побед, рейтинг и дата регистрации")
        self.assertNotContains(guest, link)

        self.client.force_login(make_player(email_suffix="member").user)
        self.assertContains(self.client.get(reverse("rating"), secure=True), link)

    def test_only_ranking_part_is_replaced(self) -> None:
        """Правки остальных разделов, сделанные в админке, сохраняются."""
        for slug, heading in migration.SECTIONS:
            with self.subTest(slug=slug):
                body = self._update(
                    slug,
                    f"<h3>1. Своё</h3><p>Правка админа</p><h3>{heading}</h3>"
                    "<p>Старый порядок</p><h3>99. Конец</h3><p>Хвост</p>",
                )

                self.assertIn("Правка админа", body)
                self.assertIn("Хвост", body)
                self.assertNotIn("Старый порядок", body)
                self.assertIn("При равном балле", body)

    def test_note_after_last_part_is_kept(self) -> None:
        """Приписка администратора под последней частью не пропадает."""
        for ending in ("<hr><p>Приписка</p>", "<h4>Важно</h4><p>Приписка</p>"):
            with self.subTest(ending=ending):
                body = self._update(
                    "rules_rating_algorithm",
                    f"<h3>10. Рейтинг игроков</h3><p>Старый порядок</p>{ending}",
                )

                self.assertNotIn("Старый порядок", body)
                self.assertTrue(body.endswith(ending))

    def test_unknown_text_is_left_alone(self) -> None:
        """Если раздел переименовали, текст не затирается."""
        self.assertEqual(
            self._update("rating_rules", "<p>Полностью свой текст</p>"),
            "<p>Полностью свой текст</p>",
        )

    def test_default_text_becomes_current_template(self) -> None:
        """Нетронутый текст после обновления совпадает с шаблоном."""
        for slug, _heading in migration.SECTIONS:
            with self.subTest(slug=slug):
                default = get_default_rules_body(slug)
                self.assertEqual(self._update(slug, default), default)
