"""Редактируемый «Балл» в карточке игрока админки."""

from __future__ import annotations

from typing import Any

from django.contrib.admin.models import LogEntry
from django.test import TestCase
from django.urls import reverse

from apps.core.sports import Sport
from apps.users.models import Player, PlayerSportProfile, SkillLevel, User
from tests.support.factories import make_player


class RankingScoreAdminTests(TestCase):
    """Организатор вводит итоговый балл, а хранится только поправка."""

    def setUp(self) -> None:
        self.client.force_login(
            User.objects.create_superuser(email="score-admin@example.test")
        )
        self.player = make_player(email_suffix="scored", points=2783.6)
        Player.objects.filter(pk=self.player.pk).update(
            matches_won=8, matches_played=11
        )
        self.url = reverse("admin:users_player_change", args=[self.player.pk])

    def _save(self, **fields: Any) -> Player:
        """Отправить форму карточки с изменёнными полями и вернуть игрока."""
        payload: dict[str, Any] = {
            "sport_profiles-TOTAL_FORMS": "0",
            "sport_profiles-INITIAL_FORMS": "0",
            "sport_profiles-MIN_NUM_FORMS": "0",
            "sport_profiles-MAX_NUM_FORMS": "1000",
            "email": "scored@example.test",
            "first_name": "Лидия",
            "is_active": "on",
            "country": "RU",
            "skill_level": SkillLevel.AMATEUR,
            "ntrp_level": "2.78",
            "total_points": "2783.6",
            "hidden_rating": "2783.6",
            "matches_played": "11",
            "matches_won": "8",
        }
        response = self.client.post(self.url, payload | fields, secure=True)
        errors = getattr(response, "context", None)
        self.assertEqual(response.status_code, 302, errors and errors.get("errors"))
        self.player.refresh_from_db()
        return self.player

    def _score_fields(self, shown: int, entered: str) -> dict[str, str]:
        """Поле «Балл»: что было показано в форме и что ввёл организатор."""
        return {"initial-ranking_score": str(shown), "ranking_score": entered}

    def test_form_shows_current_score_and_its_parts(self) -> None:
        """Видны текущий балл, расчёт по матчам и ручная поправка."""
        Player.objects.filter(pk=self.player.pk).update(ranking_adjustment=6)

        response = self.client.get(self.url, secure=True)

        self.assertContains(response, 'name="ranking_score" value="890"')
        self.assertContains(response, "По матчам: 884. Ручная поправка: +6")

    def test_entered_score_is_saved_as_adjustment(self) -> None:
        """Ввели 890 вместо 884 — сохранилась поправка +6 и запись в истории."""
        player = self._save(**self._score_fields(884, "890"))

        self.assertEqual(player.ranking_adjustment, 6)
        entry = LogEntry.objects.latest("pk")
        self.assertIn("Балл", entry.get_change_message())

    def test_score_can_be_lowered(self) -> None:
        """Балл можно не только поднять, но и опустить."""
        player = self._save(**self._score_fields(884, "880"))

        self.assertEqual(player.ranking_adjustment, -4)

    def test_adjustment_survives_new_matches(self) -> None:
        """Изменились матчи, балл не трогали — поправка остаётся прежней."""
        Player.objects.filter(pk=self.player.pk).update(ranking_adjustment=6)

        player = self._save(
            matches_played="12", matches_won="9", **self._score_fields(890, "890")
        )

        self.assertEqual(player.matches_won, 9)
        self.assertEqual(player.ranking_adjustment, 6)

    def test_score_and_matches_changed_together(self) -> None:
        """Введённый балл — итоговый, он считается от новых матчей."""
        # 9 из 12: 900 + 12 + 75 = 987.
        player = self._save(
            matches_played="12", matches_won="9", **self._score_fields(884, "990")
        )

        self.assertEqual(player.ranking_adjustment, 3)

    def test_empty_score_returns_automatic_calculation(self) -> None:
        """Очищенное поле убирает поправку."""
        Player.objects.filter(pk=self.player.pk).update(ranking_adjustment=6)

        player = self._save(**self._score_fields(890, ""))

        self.assertEqual(player.ranking_adjustment, 0)

    def test_form_without_score_field_keeps_adjustment(self) -> None:
        """Форма без поля «Балл» не сбрасывает поправку."""
        Player.objects.filter(pk=self.player.pk).update(ranking_adjustment=6)

        self.assertEqual(self._save().ranking_adjustment, 6)

    def test_padel_score_has_its_own_adjustment(self) -> None:
        """Балл падела правится в своей строке и не меняет теннисный."""
        profile = PlayerSportProfile.objects.create(
            player=self.player, sport=Sport.PADEL, matches_won=2, matches_played=4
        )
        prefix = "sport_profiles-0-"
        form = self.client.get(self.url, secure=True)
        self.assertContains(form, f'name="{prefix}ranking_score" value="254"')
        # Подсказка колонки общая: расчёт показан один раз, в поле тенниса.
        self.assertContains(form, "По матчам:", count=1)

        player = self._save(
            **{
                "sport_profiles-TOTAL_FORMS": "1",
                "sport_profiles-INITIAL_FORMS": "1",
                f"{prefix}id": str(profile.pk),
                f"{prefix}player": str(self.player.pk),
                f"{prefix}sport": Sport.PADEL,
                f"{prefix}skill_level": SkillLevel.AMATEUR,
                f"{prefix}ntrp_level": "2.50",
                f"{prefix}total_points": "300",
                f"{prefix}hidden_rating": "300",
                f"{prefix}matches_played": "4",
                f"{prefix}matches_won": "2",
                # 2 из 4: 200 + 4 + 50 = 254.
                f"initial-{prefix}ranking_score": "254",
                f"{prefix}ranking_score": "260",
            }
        )

        profile.refresh_from_db()
        self.assertEqual(profile.ranking_adjustment, 6)
        self.assertEqual(player.ranking_adjustment, 0)

    def test_new_player_form_opens(self) -> None:
        """Форма создания игрока работает и без посчитанного балла."""
        response = self.client.get(reverse("admin:users_player_add"), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="ranking_score"')
