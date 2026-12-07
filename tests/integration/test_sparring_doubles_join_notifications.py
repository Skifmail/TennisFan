"""Автор заявки получает уведомление о новом отклике на командный спарринг."""

from __future__ import annotations

from typing import ClassVar

from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.core.models import UserTelegramLink
from apps.notifications.models import Delivery
from apps.sparring.doubles_services import create_doubles_request, create_join_request
from apps.sparring.models import DoublesMatchKind, DoublesMatchRequest, TeamSide
from apps.users.models import Notification, Player
from tests.support.factories import make_player


@override_settings(
    NOTIFICATION_CENTER_ENABLED=False,
    USER_NOTIFICATIONS_EMAIL_ENABLED=True,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    TELEGRAM_BOT_SITE_BASE_URL="https://tennisfan.ru",
)
class DoublesJoinRequestNotificationTests(TestCase):
    """Новый отклик на командный или парный спарринг доходит автору заявки."""

    author: ClassVar[Player]
    partner: ClassVar[Player]
    opponent1: ClassVar[Player]
    opponent2: ClassVar[Player]

    @classmethod
    def setUpTestData(cls) -> None:
        """Создать автора с партнёром и двух соперников."""
        cls.author = make_player(
            email_suffix="join-notify-author", first_name="Иван", last_name="Автор"
        )
        cls.partner = make_player(
            email_suffix="join-notify-partner", first_name="Павел", last_name="Партнёр"
        )
        cls.opponent1 = make_player(
            email_suffix="join-notify-opponent1", first_name="Олег", last_name="Первый"
        )
        cls.opponent2 = make_player(
            email_suffix="join-notify-opponent2", first_name="Пётр", last_name="Второй"
        )

    def setUp(self) -> None:
        """Привязать автора к Telegram и очистить исходящие письма."""
        UserTelegramLink.objects.create(user=self.author.user, user_bot_chat_id=7001)
        mail.outbox.clear()

    def _request(self, *, kind: str = DoublesMatchKind.TEAM) -> DoublesMatchRequest:
        """Создать заявку автора с партнёром."""
        return create_doubles_request(
            created_by=self.author,
            partner=self.partner,
            kind=kind,
        )

    def _join(self, request: DoublesMatchRequest) -> None:
        """Сохранить отклик соперников вместе с отложенной отправкой письма."""
        with self.captureOnCommitCallbacks(execute=True):
            create_join_request(
                match_request_id=request.pk,
                created_by=self.opponent1,
                target_side=TeamSide.OPPONENT,
                players=[self.opponent1, self.opponent2],
            )

    def test_author_gets_inbox_telegram_and_email(self) -> None:
        """Автор получает запись в ЛК, сообщение в бот и письмо с именами игроков."""
        request = self._request()

        self._join(request)

        note = Notification.objects.get(
            user=self.author.user,
            event_key="sparring.doubles_join_requested",
        )
        self.assertIn(str(self.opponent1), note.message)
        self.assertIn(str(self.opponent2), note.message)
        self.assertEqual(note.url, reverse("doubles_detail", args=[request.pk]))

        delivery = Delivery.objects.get(
            user=self.author.user,
            channel="telegram",
            event_key="sparring.doubles_join_requested",
        )
        text = delivery.telegram_payload["text"]
        self.assertIn(str(self.opponent1), text)
        self.assertIn(str(self.opponent2), text)
        self.assertIn(
            "https://tennisfan.ru" + reverse("doubles_detail", args=[request.pk]),
            text,
        )

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, [self.author.user.email])
        self.assertIn(str(self.opponent1), message.body)
        self.assertIn(reverse("doubles_detail", args=[request.pk]), message.body)

    def test_email_reaches_author_without_telegram_link(self) -> None:
        """Письмо уходит даже без привязки к боту, а Telegram не ставится в очередь."""
        UserTelegramLink.objects.filter(user=self.author.user).delete()
        request = self._request(kind=DoublesMatchKind.CLASSIC)

        self._join(request)

        self.assertTrue(
            Notification.objects.filter(
                user=self.author.user,
                event_key="sparring.doubles_join_requested",
            ).exists()
        )
        self.assertFalse(
            Delivery.objects.filter(
                user=self.author.user,
                channel="telegram",
                event_key="sparring.doubles_join_requested",
            ).exists()
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.author.user.email])
        self.assertIn("парный матч 2×2", mail.outbox[0].body)

    def test_failed_join_leaves_no_notifications(self) -> None:
        """Отклонённый проверками отклик не создаёт уведомлений автору."""
        request = self._request()

        with self.assertRaises(ValueError):
            create_join_request(
                match_request_id=request.pk,
                created_by=self.opponent1,
                target_side=TeamSide.OPPONENT,
                players=[self.opponent1, self.opponent1],
            )

        self.assertFalse(
            Notification.objects.filter(
                event_key="sparring.doubles_join_requested"
            ).exists()
        )
        self.assertFalse(Delivery.objects.exists())
        self.assertFalse(mail.outbox)

    def test_join_request_notification_is_repeatable(self) -> None:
        """Каждый новый отклик создаёт отдельное уведомление автору."""
        request = self._request()

        with self.captureOnCommitCallbacks(execute=True):
            create_join_request(
                match_request_id=request.pk,
                created_by=self.opponent1,
                target_side=TeamSide.OPPONENT,
                players=[self.opponent1],
            )
            create_join_request(
                match_request_id=request.pk,
                created_by=self.opponent2,
                target_side=TeamSide.OPPONENT,
                players=[self.opponent2],
            )

        self.assertEqual(
            Notification.objects.filter(
                user=self.author.user,
                event_key="sparring.doubles_join_requested",
            ).count(),
            2,
        )
        self.assertEqual(len(mail.outbox), 2)
