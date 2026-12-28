"""Украденная сессия или чужой email не дают закрепиться в аккаунте."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.http import HttpResponseBase
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from apps.users.forms import PlayerProfileForm
from apps.users.models import EmailVerificationToken, Player, SocialIdentity, User
from tests.support.factories import make_player

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("deny_external_network")]

PASSWORD = "OldStrongPass123!"
NEW_PASSWORD = "NewStrongPass456!"
OLD_EMAIL = "p_takeover@test.local"
NEW_EMAIL = "new@test.local"
PROVIDERS = {
    "yandex": {
        "enabled": True,
        "client_id": "id",
        "client_secret": "secret",
        "redirect_uri": "https://testserver/social/yandex/callback/",
    }
}


@pytest.fixture(autouse=True)
def _clear_limits() -> None:
    """Сбросить счётчики попыток между тестами."""
    cache.clear()


@pytest.fixture
def player() -> Player:
    """Создать игрока с паролем и подтверждённым email."""
    return make_player(
        email_suffix="takeover",
        password=PASSWORD,
        email_verified=True,
        first_name="Анна",
        last_name="Белова",
    )


def _make_passwordless(user: User) -> User:
    """Оставить пользователю только вход через соцсеть."""
    user.set_unusable_password()
    user.save(update_fields=["password"])
    return user


def _expire_login(user: User) -> None:
    """Сделать последний вход давним."""
    User.objects.filter(pk=user.pk).update(
        last_login=timezone.now() - timedelta(hours=2)
    )


def _edit(client: Client, **data: str) -> HttpResponseBase:
    """Отправить форму профиля."""
    fields = {
        "first_name": "Анна",
        "last_name": "Белова",
        "city": "Москва",
        "country": "RU",
        "email": OLD_EMAIL,
        **data,
    }
    with (
        patch("apps.core.email_service.send_email_verification"),
        TestCase.captureOnCommitCallbacks(execute=True),
    ):
        return client.post(reverse("profile_edit"), fields, secure=True)


@pytest.mark.parametrize("password", ["", "wrong"])
def test_email_change_requires_current_password(
    client: Client, player: Player, password: str
) -> None:
    """Без верного пароля адрес входа остаётся прежним."""
    client.force_login(player.user)

    response = _edit(client, email=NEW_EMAIL, current_password=password)

    assert response.status_code == 200
    player.user.refresh_from_db()
    assert player.user.email == OLD_EMAIL
    assert player.user.email_verified is True


def test_email_change_notifies_previous_address(client: Client, player: Player) -> None:
    """С паролем адрес меняется, а прежний получает предупреждение."""
    client.force_login(player.user)

    with patch("apps.core.email_service._send_html_email", return_value=True) as send:
        response = _edit(client, email=NEW_EMAIL, current_password=PASSWORD)

    assert response.status_code == 302
    player.user.refresh_from_db()
    assert player.user.email == NEW_EMAIL
    assert player.user.email_verified is False
    assert [call.kwargs["recipient"] for call in send.call_args_list] == [OLD_EMAIL]
    assert NEW_EMAIL not in send.call_args.kwargs["context"]["change"]


def test_other_fields_and_letter_case_need_no_password(
    client: Client, player: Player
) -> None:
    """Обычное сохранение профиля не спрашивает пароль и не сбрасывает email."""
    User.objects.filter(pk=player.user_id).update(email="P_Takeover@test.local")
    client.force_login(player.user)

    response = _edit(client, first_name="Мария")

    assert response.status_code == 302
    player.user.refresh_from_db()
    assert player.user.first_name == "Мария"
    assert player.user.email_verified is True


def test_password_guessing_is_limited(client: Client, player: Player) -> None:
    """После пяти ошибок не проходит и верный пароль."""
    client.force_login(player.user)
    for _ in range(5):
        _edit(client, email=NEW_EMAIL, current_password="wrong")

    _edit(client, email=NEW_EMAIL, current_password=PASSWORD)

    player.user.refresh_from_db()
    assert player.user.email == OLD_EMAIL


def test_email_changes_are_limited(client: Client, player: Player) -> None:
    """Через профиль нельзя рассылать письма по чужим адресам."""
    client.force_login(player.user)
    for number in range(6):
        _edit(client, email=f"n{number}@test.local", current_password=PASSWORD)

    player.user.refresh_from_db()
    assert player.user.email == "n4@test.local"


@pytest.mark.parametrize("is_recent", [True, False])
def test_passwordless_email_change_requires_recent_login(
    client: Client, player: Player, is_recent: bool
) -> None:
    """Без пароля владельца подтверждает только недавний вход."""
    client.force_login(_make_passwordless(player.user))
    if not is_recent:
        _expire_login(player.user)

    _edit(client, email=NEW_EMAIL)

    player.user.refresh_from_db()
    assert (player.user.email == NEW_EMAIL) is is_recent


@pytest.mark.parametrize("is_recent", [True, False])
def test_first_password_requires_recent_login(
    client: Client, player: Player, is_recent: bool
) -> None:
    """Давняя сессия не может задать пароль и так закрепиться в аккаунте."""
    client.force_login(_make_passwordless(player.user))
    if not is_recent:
        _expire_login(player.user)

    client.post(
        reverse("social_set_password"),
        {"new_password1": NEW_PASSWORD, "new_password2": NEW_PASSWORD},
        secure=True,
    )

    player.user.refresh_from_db()
    assert player.user.has_usable_password() is is_recent


def test_profile_save_does_not_restore_stale_access_flags(player: Player) -> None:
    """Сохранение профиля не отменяет блокировку, выданную в это же время."""
    stale = User.objects.get(pk=player.user_id)
    User.objects.filter(pk=player.user_id).update(is_active=False, password="!reset")
    form = PlayerProfileForm(
        {"first_name": "Анна", "last_name": "Белова", "city": "Москва"},
        instance=player,
        user=stale,
    )
    assert form.is_valid(), form.errors

    form.save()

    player.user.refresh_from_db()
    assert player.user.is_active is False
    assert player.user.password == "!reset"


def _connect(client: Client, **data: str) -> HttpResponseBase:
    """Пройти форму привязки Яндекса до перехода во внешний сервис."""
    url = reverse("social_start", args=["yandex"])
    page = client.post(url, {"process": "connect"}, secure=True)
    if page.status_code != 200:
        return page
    token = page.context["form"]["token"].value()  # type: ignore[attr-defined]
    form = {"process": "connect", "personal_data": "on", "terms": "on", "token": token}
    return client.post(url, {**form, **data}, secure=True)


def _callback(client: Client, started: HttpResponseBase) -> None:
    """Вернуться из Яндекса с подтверждённым аккаунтом."""
    state = parse_qs(urlparse(started["Location"]).query)["state"][0]
    with (
        patch(
            "apps.users.social_views.fetch_identity", return_value={"subject": "evil"}
        ),
        TestCase.captureOnCommitCallbacks(execute=True),
    ):
        client.get(
            reverse("social_callback", args=["yandex"]),
            {"code": "code", "state": state},
            secure=True,
        )


@override_settings(SOCIAL_AUTH_PROVIDERS=PROVIDERS)
def test_unverified_account_cannot_connect_social(
    client: Client, player: Player
) -> None:
    """Аккаунт на чужой неподтверждённый email не получает второй вход."""
    User.objects.filter(pk=player.user_id).update(email_verified=False)
    client.force_login(player.user)

    response = _connect(client, current_password=PASSWORD)

    assert response["Location"] == reverse("social_connections")


@override_settings(SOCIAL_AUTH_PROVIDERS=PROVIDERS)
def test_email_change_during_connect_stops_linking(
    client: Client, player: Player
) -> None:
    """Подтверждение email проверяется и при возврате из соцсети."""
    client.force_login(player.user)
    started = _connect(client, current_password=PASSWORD)
    User.objects.filter(pk=player.user_id).update(email_verified=False)

    _callback(client, started)

    assert not SocialIdentity.objects.exists()


@override_settings(SOCIAL_AUTH_PROVIDERS=PROVIDERS)
@pytest.mark.parametrize("password", ["", "wrong"])
def test_connect_requires_current_password(
    client: Client, player: Player, password: str
) -> None:
    """Без пароля привязка не начинается, а форма остаётся на экране."""
    client.force_login(player.user)

    response = _connect(client, current_password=password)

    assert response.status_code == 400
    assert 'name="current_password"' in response.content.decode()  # type: ignore[attr-defined]


@override_settings(SOCIAL_AUTH_PROVIDERS=PROVIDERS)
def test_connect_notifies_owner(client: Client, player: Player) -> None:
    """О новом способе входа приходит письмо."""
    client.force_login(player.user)

    with patch("apps.core.email_service._send_html_email", return_value=True) as send:
        _callback(client, _connect(client, current_password=PASSWORD))

    assert SocialIdentity.objects.filter(user=player.user).exists()
    assert [call.kwargs["recipient"] for call in send.call_args_list] == [OLD_EMAIL]


def test_password_reset_removes_social_logins(client: Client, player: Player) -> None:
    """После восстановления доступа чужая привязка больше не пускает в аккаунт."""
    SocialIdentity.objects.create(user=player.user, provider="yandex", subject="evil")
    uid = urlsafe_base64_encode(force_bytes(player.user_id))
    token = default_token_generator.make_token(player.user)
    page = client.get(reverse("password_reset_confirm", args=[uid, token]), secure=True)

    client.post(
        page["Location"],
        {"new_password1": NEW_PASSWORD, "new_password2": NEW_PASSWORD},
        secure=True,
    )

    player.user.refresh_from_db()
    assert player.user.check_password(NEW_PASSWORD)
    assert not SocialIdentity.objects.exists()


def test_copied_cookie_stops_working_after_logout(
    client: Client, player: Player
) -> None:
    """Скопированная cookie бесполезна после выхода владельца."""
    client.force_login(player.user)
    stolen = Client()
    name = settings.SESSION_COOKIE_NAME
    stolen.cookies[name] = client.cookies[name].value
    url = reverse("profile_edit")
    assert stolen.get(url, secure=True).status_code == 200

    client.post(reverse("logout"), secure=True)

    assert stolen.get(url, secure=True).status_code == 302


def test_verification_link_is_single_use(client: Client, player: Player) -> None:
    """Погашенная при смене адреса ссылка не подтверждает новый адрес."""
    User.objects.filter(pk=player.user_id).update(email_verified=False)
    token = EmailVerificationToken.objects.create(
        user=player.user, token="t1", expires_at=timezone.now() + timedelta(days=1)
    )
    url = reverse("verify_email_confirm", args=[token.token])
    client.get(url, secure=True)
    User.objects.filter(pk=player.user_id).update(email_verified=False)

    client.get(url, secure=True)

    player.user.refresh_from_db()
    assert player.user.email_verified is False
