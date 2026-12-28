"""Данные игроков и клубов не превращаются в разметку сообщений бота."""

from collections.abc import Callable
from datetime import timedelta
from html.parser import HTMLParser
from types import SimpleNamespace
from typing import Any

import pytest
from django.utils import timezone
from pytest_mock import MockerFixture

from apps.sparring.models import SparringRequest, SparringResponse
from apps.telegram_bot import notifications, views
from apps.tournaments.models import Match
from apps.users.models import Player
from tests.support.factories import make_club, make_player, make_tournament

pytestmark = pytest.mark.django_db

EVIL = '<a href="https://evil.test">Жми</a><b>'
EVIL_ATTRIBUTE = 'x"><a href="https://evil.test">Жми</a>'


class _Markup(HTMLParser):
    """Собирает ссылки и проверяет парность тегов."""

    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []
        self.opened: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.opened.append(tag)
        self.links.extend(value or "" for name, value in attrs if name == "href")

    def handle_endtag(self, tag: str) -> None:
        assert self.opened and self.opened.pop() == tag


def _assert_safe(text: str) -> None:
    """Проверяет отсутствие чужих ссылок и целостность разметки.

    Args:
        text: Готовый HTML-текст для Telegram.
    """
    parser = _Markup()
    parser.feed(text)
    parser.close()
    assert parser.opened == []
    assert not [link for link in parser.links if link.startswith("https://evil.test")]
    assert "evil.test" in text


def _players() -> tuple[Player, Player]:
    """Создаёт получателя и игрока с разметкой в имени и контактах."""
    victim = make_player(email_suffix="tg-victim")
    attacker = make_player(email_suffix="tg-attacker", first_name=EVIL)
    Player.objects.filter(pk=attacker.pk).update(
        telegram=EVIL_ATTRIBUTE, max_contact="https://max.test/" + EVIL_ATTRIBUTE
    )
    attacker.refresh_from_db()
    return victim, attacker


def _match(victim: Player, attacker: Player, **kwargs: Any) -> Match:
    """Создаёт предстоящий матч без сигнальных рассылок по умолчанию."""
    return Match.objects.create(
        player1=victim,
        player2=attacker,
        status=Match.MatchStatus.SCHEDULED,
        deadline=timezone.now() + timedelta(days=2),
        **kwargs,
    )


@pytest.fixture
def sent(mocker: MockerFixture) -> list[str]:
    """Перехватывает тексты до очереди и внешней сети.

    Args:
        mocker: Подмена транспорта.

    Returns:
        Список отправленных текстов.
    """
    texts: list[str] = []

    def capture(_user: Any, text: str, *_args: Any, **_kwargs: Any) -> bool:
        texts.append(text)
        return True

    mocker.patch("apps.telegram_bot.services.is_configured", return_value=True)
    mocker.patch("apps.telegram_bot.services.send_to_user", side_effect=capture)
    mocker.patch(
        "apps.telegram_bot.services.send_message",
        side_effect=lambda chat, text, **_kw: (int(capture(chat, text)), True),
    )
    mocker.patch("apps.telegram_bot.views._answer_callback")
    for target in (
        "apps.telegram_bot.notifications.send_to_user_by_user",
        "apps.clubs.notifications.send_to_user_by_user",
        "apps.tournaments.cancel.send_to_user_by_user",
        "apps.tournaments.withdraw.send_to_user_by_user",
        "apps.tournaments.postpayment.send_to_user_by_user",
    ):
        mocker.patch(target, side_effect=capture)
    return texts


def test_match_created_when_contacts_contain_markup_should_escape(
    sent: list[str],
) -> None:
    """Контакты соперника не закрывают атрибут ссылки."""
    victim, attacker = _players()
    match = _match(victim, attacker, match_type=Match.MatchType.SPARRING)
    sent.clear()
    notifications.notify_match_created(match)
    assert len(sent) == 2
    for text in sent:
        _assert_safe(text)


def test_proposal_rejected_when_names_contain_markup_should_escape(
    sent: list[str],
) -> None:
    """Имена и турнир в отказе показываются обычным текстом."""
    victim, attacker = _players()
    tournament = make_tournament(name=EVIL)
    match = _match(victim, attacker, tournament=tournament)
    proposal: Any = SimpleNamespace(
        match=match,
        proposer=victim,
        proposer_id=victim.pk,
        result=Match.ResultChoice.WIN,
        status=Match.ProposalStatus.REJECTED,
        player1_set1=6,
        player2_set1=4,
        player1_set2=None,
        player2_set2=None,
        player1_set3=None,
        player2_set3=None,
    )
    sent.clear()
    notifications.notify_proposal_rejected(proposal)
    assert len(sent) == 1
    _assert_safe(sent[0])


@pytest.mark.parametrize(
    "notify",
    [
        lambda user, t: notifications.notify_tournament_registered(user, t),
        lambda user, t: notifications.notify_tournament_removed_refund(user, t, ""),
        lambda user, t: notifications.notify_postpayment_opened(
            user, t, "100", "завтра", "https://site.test"
        ),
        lambda user, t: notifications.notify_postpayment_1h_reminder(
            user, t, "завтра", "https://site.test"
        ),
        lambda user, t: notifications.notify_postpayment_removed(user, t),
    ],
)
def test_tournament_notice_when_name_contains_markup_should_escape(
    sent: list[str], notify: Callable[[Any, Any], None]
) -> None:
    """Название и город турнира, заданные менеджером клуба, экранируются.

    Args:
        sent: Перехваченные тексты.
        notify: Проверяемое уведомление.
    """
    player = make_player(email_suffix="tg-tour")
    tournament = make_tournament(name=EVIL, city=EVIL)
    sent.clear()
    notify(player.user, tournament)
    assert len(sent) == 1
    _assert_safe(sent[0])


@pytest.mark.parametrize("notify", ["notify_bracket_formed", "notify_tournament_start"])
def test_group_notice_when_name_contains_markup_should_escape(
    sent: list[str], notify: str
) -> None:
    """Массовые сообщения участникам тоже экранируются.

    Args:
        sent: Перехваченные тексты.
        notify: Имя функции уведомления.
    """
    player = make_player(email_suffix="tg-group")
    tournament = make_tournament(name=EVIL, city=EVIL)
    tournament.participants.add(player)
    sent.clear()
    getattr(notifications, notify)(tournament)
    assert len(sent) == 1
    _assert_safe(sent[0])


def test_candidates_when_respondent_name_contains_markup_should_escape(
    sent: list[str], mocker: MockerFixture
) -> None:
    """Список откликнувшихся остаётся доступен и не содержит чужих ссылок."""
    victim, attacker = _players()
    request = SparringRequest.objects.create(player=victim, city="Казань")
    SparringResponse.objects.create(sparring_request=request, respondent=attacker)
    mocker.patch(
        "apps.telegram_bot.views._get_link_by_chat_id",
        return_value=SimpleNamespace(user=victim.user),
    )
    sent.clear()
    views._handle_sparring_callback(
        {
            "id": "1",
            "callback_data": f"sparring_req_{request.pk}",
            "message": {"chat": {"id": 5}, "message_id": 1},
        }
    )
    assert len(sent) == 1
    _assert_safe(sent[0])


@pytest.mark.parametrize("kind", ["overview", "sparring", "tournament", "result"])
def test_match_menu_when_names_contain_markup_should_escape(
    sent: list[str], mocker: MockerFixture, kind: str
) -> None:
    """Списки матчей и ввод счёта не ломаются из-за имени соперника.

    Args:
        sent: Перехваченные тексты.
        mocker: Подмена привязки чата.
        kind: Проверяемый экран бота.
    """
    victim, attacker = _players()
    tournament = make_tournament(name=EVIL)
    match = _match(
        attacker if kind == "result" else victim,
        victim if kind == "result" else attacker,
        tournament=None if kind == "sparring" else tournament,
        match_type=(
            Match.MatchType.SPARRING
            if kind == "sparring"
            else Match.MatchType.TOURNAMENT
        ),
        round_name=EVIL,
    )
    sent.clear()
    if kind == "result":
        mocker.patch(
            "apps.telegram_bot.views._get_link_by_chat_id",
            return_value=SimpleNamespace(user=attacker.user),
        )
        views._handle_result_enter_callback(
            {
                "id": "1",
                "callback_data": f"result_enter_{match.pk}",
                "message": {"chat": {"id": 5}, "message_id": 1},
            }
        )
    else:
        action = {
            "overview": "menu_my_matches",
            "sparring": "my_matches_sparring",
            "tournament": f"my_matches_tour_{tournament.pk}",
        }[kind]
        views._handle_menu_callback_action(5, None, action, victim.user, victim)
    assert len(sent) == 1
    _assert_safe(sent[0])


def test_club_notices_when_names_contain_markup_should_escape(
    sent: list[str], mocker: MockerFixture
) -> None:
    """Имена участников и клуба не превращаются в разметку."""
    from apps.clubs import notifications as club_notifications

    club: Any = make_club(name=EVIL)
    applicant = make_player(email_suffix="tg-club", first_name=EVIL).user
    admin = make_player(email_suffix="tg-club-admin").user
    member: Any = SimpleNamespace(user=admin, pk=1)
    mocker.patch.object(club_notifications, "_get_club_admins", return_value=[member])
    mocker.patch.object(club_notifications, "_should_send_telegram", return_value=True)
    mocker.patch.object(club_notifications, "_should_send_email", return_value=False)
    sent.clear()
    club_notifications.send_new_member_notification(
        club, SimpleNamespace(user=applicant, pk=2)
    )
    club_notifications.send_fee_reminder_notifications(club, member, 3, 100, "2026-12")
    club_notifications.send_fee_overdue_notifications(club, member, 100, "2026-12")
    club_notifications.send_tournament_reminder(club, member, EVIL, "завтра", EVIL)
    assert len(sent) == 4
    for text in sent:
        _assert_safe(text)


def test_withdrawal_when_names_contain_markup_should_escape(sent: list[str]) -> None:
    """Снятие участника уведомляет без разметки из имени и названия."""
    from apps.tournaments import withdraw

    victim, attacker = _players()
    tournament = make_tournament(name=EVIL)
    match = _match(victim, attacker, tournament=tournament)
    sent.clear()
    withdraw._notify_withdrawn_user(
        attacker.user,
        tournament,
        match_lines=[EVIL],
        refunded_ft=False,
        refund_request=None,
    )
    withdraw._notify_opponents(
        tournament,
        withdrawn_label=str(attacker),
        closed_matches=[match],
        withdrawn_player=attacker,
    )
    assert len(sent) == 2
    for text in sent:
        _assert_safe(text)
