"""Подписи ленты для парного и командного спарринга и согласование по полу."""

from types import SimpleNamespace

from django.test import SimpleTestCase

from apps.core.activity import (
    actor_verb,
    doubles_sparring_noun,
    inflect_activity_description,
)
from apps.core.models import PlatformActivityEvent


class DoublesActivityLabelTest(SimpleTestCase):
    """Бейдж и текст события должны называть один и тот же вид спарринга."""

    def test_old_team_event_badge_matches_description(self) -> None:
        event = PlatformActivityEvent(
            event_type=PlatformActivityEvent.EventType.DOUBLES_CREATED,
            description="Создал парный спарринг (Командный спарринг)",
        )
        self.assertEqual(event.get_feed_badge(), "Создан командный спарринг")
        self.assertEqual(event.get_feed_description(), "Создал командный спарринг")

    def test_old_classic_event_drops_redundant_kind(self) -> None:
        event = PlatformActivityEvent(
            event_type=PlatformActivityEvent.EventType.DOUBLES_CREATED,
            description="Создал парный спарринг (Парный 2×2)",
        )
        self.assertEqual(event.get_feed_badge(), "Создан парный спарринг")
        self.assertEqual(event.get_feed_description(), "Создал парный спарринг")

    def test_metadata_kind_sets_team_badge(self) -> None:
        event = PlatformActivityEvent(
            event_type=PlatformActivityEvent.EventType.DOUBLES_CREATED,
            description="Создал командный спарринг",
            metadata={"sparring_kind": "team"},
        )
        self.assertEqual(event.sparring_kind(), "team")
        self.assertEqual(event.get_feed_badge(), "Создан командный спарринг")

    def test_doubles_sparring_noun(self) -> None:
        self.assertEqual(doubles_sparring_noun("team"), "командный спарринг")
        self.assertEqual(doubles_sparring_noun("classic"), "парный спарринг")

    def test_inflect_activity_description_handles_all_verbs_and_guards(self) -> None:
        cases = (
            ("Зарегистрировался на платформе", "Зарегистрировалась на платформе"),
            ("Внёс результат матча: А vs Б", "Внесла результат матча: А vs Б"),
            ("Подтвердил результат матча", "Подтвердила результат матча"),
            ("Отклонил результат матча", "Отклонила результат матча"),
            (
                "Создал заявку на спарринг (Москва)",
                "Создала заявку на спарринг (Москва)",
            ),
            ("Откликнулся на спарринг", "Откликнулась на спарринг"),
            ("Одобрил отклик на свой спарринг", "Одобрила отклик на свой спарринг"),
            ("Пригласил игрока на спарринг", "Пригласила игрока на спарринг"),
            ("Подал заявку в клуб «Теннис»", "Подала заявку в клуб «Теннис»"),
            ("Вступил в клуб «Теннис»", "Вступила в клуб «Теннис»"),
            ("Опубликовал тренировку «Утро»", "Опубликовала тренировку «Утро»"),
            ("Записался на тренировку", "Записалась на тренировку"),
            ("Оставил комментарий к матчу", "Оставила комментарий к матчу"),
            ("Отменил подписку", "Отменила подписку"),
            ("Добавил фото в турнир «Кубок»", "Добавила фото в турнир «Кубок»"),
        )
        for male_text, female_text in cases:
            with self.subTest(text=male_text):
                self.assertEqual(
                    inflect_activity_description(male_text, gender="female"),
                    female_text,
                )
                self.assertEqual(
                    inflect_activity_description(female_text, gender="male"),
                    male_text,
                )
                self.assertEqual(
                    inflect_activity_description(female_text, gender=""),
                    female_text,
                )

        self.assertEqual(
            inflect_activity_description(
                "Внес результат матча: А vs Б", gender="female"
            ),
            "Внесла результат матча: А vs Б",
        )

        announcement = "Создал новый раздел на сайте."
        self.assertEqual(
            inflect_activity_description(
                announcement,
                gender="female",
                event_type=PlatformActivityEvent.EventType.ADMIN_ANNOUNCEMENT,
            ),
            announcement,
        )

    def test_actor_verb_defaults_to_male_when_gender_unspecified(self) -> None:
        female_user = SimpleNamespace(
            player=SimpleNamespace(gender="female", is_bye=False)
        )
        male_user = SimpleNamespace(player=SimpleNamespace(gender="male", is_bye=False))
        unknown_user = SimpleNamespace(player=SimpleNamespace(gender="", is_bye=False))
        self.assertEqual(actor_verb(female_user, "Внёс", "Внесла"), "Внесла")  # type: ignore[arg-type]
        self.assertEqual(actor_verb(male_user, "Внёс", "Внесла"), "Внёс")  # type: ignore[arg-type]
        self.assertEqual(actor_verb(unknown_user, "Внёс", "Внесла"), "Внёс")  # type: ignore[arg-type]
        self.assertEqual(actor_verb(None, "Внёс", "Внесла"), "Внёс")
