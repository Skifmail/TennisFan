"""Правила рейтинга: порядок при равном балле и бережное обновление текста."""

from __future__ import annotations

from importlib import import_module

from django.apps import apps as django_apps
from django.test import TestCase
from django.urls import reverse
from django.utils.html import strip_tags

from apps.content.models import RulesSection
from apps.content.rules_defaults import get_default_rules_body
from apps.users.ranking import (
    MATCH_WEIGHT,
    WIN_RATE_WEIGHT,
    WIN_WEIGHT,
    ranking_score,
)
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

    def _help_block(self) -> str:
        """Вернуть разметку блока «Как рассчитывается рейтинг»."""
        html = self.client.get(reverse("rating"), secure=True).content.decode()
        return html[html.index('<details class="rating-help"') :].split("</details>")[0]

    def test_rating_page_hides_calculation_under_button(self) -> None:
        """Расчёт свёрнут под кнопкой, порядок при равном балле совпадает с кодом."""
        block = self._help_block()

        self.assertIn("Как рассчитывается рейтинг", block.split("</summary>")[0])
        self.assertNotIn(" open", block.split(">")[0])
        steps = [
            block.index(f">{step}</strong>")
            for step in ("Кубки", "Процент побед", "Рейтинг силы", "Дата регистрации")
        ]
        self.assertEqual(steps, sorted(steps))
        for text in ("Чемпион сезона", "поправк", "0 баллов"):
            with self.subTest(text=text):
                self.assertIn(text, block)

    def test_rating_page_example_matches_real_score(self) -> None:
        """Слагаемые и сумма в примере такие же, как в настоящем расчёте."""
        text = " ".join(strip_tags(self._help_block()).split())

        self.assertIn("8 побед в 11 матчах", text)
        self.assertIn(f"800 + 11 + 73 = {ranking_score(8, 11)}", text)
        self.assertIn(f"+{WIN_WEIGHT:.0f} за каждую победу", text)
        self.assertIn(f"+{MATCH_WEIGHT:.0f} за каждый матч", text)
        self.assertIn(f"+{WIN_RATE_WEIGHT:.0f} за каждый процент побед", text)

    def test_rating_page_links_to_rules_for_members_only(self) -> None:
        """Кнопка «Подробнее в правилах» есть у вошедших: гостю раздел закрыт."""
        link = f'href="{reverse("rules")}#rating-rules"'
        self.assertNotIn(link, self._help_block())

        self.client.force_login(make_player(email_suffix="member").user)

        block = self._help_block()
        self.assertIn(link, block)
        self.assertIn("Подробнее в правилах", block)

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
