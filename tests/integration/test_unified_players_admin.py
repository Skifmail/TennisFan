"""Интеграционные тесты единого раздела «Игроки» (объединение User + Player в Django Admin)."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth.models import Group, Permission
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.core.models import LegalAcceptanceLog
from apps.core.sports import Sport
from apps.notifications.models import Delivery
from apps.payments.models import PaymentRecord, SavedPaymentMethod
from apps.tournaments.models import Match
from apps.users.models import (
    Notification,
    NtrpTestResult,
    Player,
    PlayerSportProfile,
    SkillLevel,
    SocialIdentity,
    User,
)

pytestmark = pytest.mark.django_db


def _inline_management_payload(
    prefix: str = "sport_profiles", total: int = 0, initial: int = 0
) -> dict[str, str]:
    """Сформировать обязательные поля management_form для табличного инлайна."""
    return {
        f"{prefix}-TOTAL_FORMS": str(total),
        f"{prefix}-INITIAL_FORMS": str(initial),
        f"{prefix}-MIN_NUM_FORMS": "0",
        f"{prefix}-MAX_NUM_FORMS": "1000",
    }


def test_sidebar_hides_users_and_keeps_single_players_item(client: Client) -> None:
    """В боковом меню отображается единый пункт «Игроки», а дублирующий «Пользователи» скрыт."""
    admin_user = User.objects.create_superuser(email="nav-admin@example.test")
    client.force_login(admin_user)

    response = client.get(reverse("admin:users_player_changelist"), secure=True)
    assert response.status_code == 200
    html = response.content.decode("utf-8")

    players_url = reverse("admin:users_player_changelist")
    users_url = reverse("admin:users_user_changelist")
    assert f'href="{players_url}"' in html
    assert f'href="{users_url}"' not in html


def test_legacy_user_routes_redirect_to_players_except_popups_and_unlinked(
    client: Client,
) -> None:
    """Старые ссылки User ведут в «Игроки», сохраняя работу попапов, autocomplete и системных аккаунтов."""
    admin_user = User.objects.create_superuser(email="redirect-admin@example.test")
    linked_user = User.objects.create_user(
        email="linked@example.test", first_name="Илья", last_name="Орлов"
    )
    player = Player.objects.create(user=linked_user)
    unlinked_user = User.objects.create_user(email="system-only@example.test")

    client.force_login(admin_user)

    # Обычный переход на старый список пользователей редиректит в «Игроки»
    resp_list = client.get(reverse("admin:users_user_changelist"), secure=True)
    assert resp_list.status_code == 302
    assert resp_list["Location"] == reverse("admin:users_player_changelist")

    # Попап выбора raw_id_fields остаётся полностью рабочим
    resp_popup = client.get(
        f"{reverse('admin:users_user_changelist')}?_popup=1&_to_field=id",
        secure=True,
    )
    assert resp_popup.status_code == 200

    # Autocomplete по полю user в других приложениях работает штатно
    resp_auto = client.get(
        reverse("admin:autocomplete"),
        {
            "app_label": "subscriptions",
            "model_name": "usersubscription",
            "field_name": "user",
            "term": "linked@example.test",
        },
        secure=True,
    )
    assert resp_auto.status_code == 200
    payload = resp_auto.json()
    assert any(str(linked_user.pk) == item["id"] for item in payload["results"])

    # Переход в карточку User с профилем Player ведёт в единую карточку Player
    resp_change_linked = client.get(
        reverse("admin:users_user_change", args=[linked_user.pk]), secure=True
    )
    assert resp_change_linked.status_code == 302
    assert resp_change_linked["Location"] == reverse(
        "admin:users_player_change", args=[player.pk]
    )

    # Редкий системный аккаунт без Player открывается без ошибки
    resp_change_unlinked = client.get(
        reverse("admin:users_user_change", args=[unlinked_user.pk]), secure=True
    )
    assert resp_change_unlinked.status_code == 200


def test_add_player_creates_user_and_player_in_single_step(client: Client) -> None:
    """Форма «Добавить игрока» за один шаг создаёт и аккаунт User, и профиль Player."""
    admin_user = User.objects.create_superuser(email="creator-admin@example.test")
    client.force_login(admin_user)

    add_url = reverse("admin:users_player_add")
    get_resp = client.get(add_url, secure=True)
    assert get_resp.status_code == 200

    post_data = {
        **_inline_management_payload(),
        "email": "NewPlayer@Example.test",
        "password1": "StrongPass!2026",
        "password2": "StrongPass!2026",
        "first_name": "Максим",
        "last_name": "Соколов",
        "phone": "+79991112233",
        "email_verified": "on",
        "is_active": "on",
        "country": "RU",
        "city": "Москва",
        "birth_date": "1996-04-15",
        "gender": "male",
        "forehand": "right",
        "bio": "Играю агрессивно на задней линии",
        "telegram": "@msokolov",
        "whatsapp": "+79991112233",
        "max_contact": "",
        "skill_level": SkillLevel.EXPERIENCED,
        "ntrp_level": "3.50",
        "total_points": "650",
        "hidden_rating": "650",
        "matches_played": "10",
        "matches_won": "7",
        "tennis_entry_level_set": "on",
        "is_verified": "on",
    }
    resp = client.post(add_url, post_data, secure=True)
    assert resp.status_code == 302

    created_user = User.objects.get(email="newplayer@example.test")
    assert created_user.check_password("StrongPass!2026")
    assert created_user.first_name == "Максим"
    assert created_user.last_name == "Соколов"
    assert created_user.phone == "+79991112233"
    assert created_user.email_verified is True
    assert created_user.is_active is True

    created_player = Player.objects.get(user=created_user)
    assert created_player.city == "Москва"
    assert created_player.age is not None and created_player.age >= 29
    assert created_player.skill_level == SkillLevel.EXPERIENCED
    assert created_player.ntrp_level == Decimal("3.50")
    assert created_player.is_verified is True
    assert PlayerSportProfile.objects.filter(
        player=created_player, sport=Sport.TENNIS
    ).exists()


def test_edit_player_updates_user_player_padel_and_protects_self_lockout(
    client: Client,
) -> None:
    """Редактирование карточки обновляет User, Player, профиль Падела и защищает от самоблокировки."""
    admin_user = User.objects.create_superuser(email="super@example.test")
    admin_player = Player.objects.create(user=admin_user)

    mod_group = Group.objects.create(name="Модераторы")
    target_user = User.objects.create_user(
        email="before@example.test",
        first_name="Анна",
        last_name="Белова",
        phone="+79001112233",
    )
    target_player = Player.objects.create(
        user=target_user,
        city="Казань",
        skill_level=SkillLevel.NOVICE,
        ntrp_level=Decimal("2.00"),
    )

    client.force_login(admin_user)
    change_url = reverse("admin:users_player_change", args=[target_player.pk])

    # Редактируем все секции + добавляем инлайн Падела
    post_data = {
        **_inline_management_payload(total=1, initial=0),
        "sport_profiles-0-id": "",
        "sport_profiles-0-player": str(target_player.pk),
        "sport_profiles-0-sport": Sport.PADEL,
        "sport_profiles-0-skill_level": SkillLevel.AMATEUR,
        "sport_profiles-0-ntrp_level": "2.50",
        "sport_profiles-0-total_points": "300",
        "sport_profiles-0-hidden_rating": "300",
        "sport_profiles-0-matches_played": "4",
        "sport_profiles-0-matches_won": "2",
        "sport_profiles-0-entry_level_set": "on",
        "email": "after@example.test",
        "first_name": "Анна-Мария",
        "last_name": "Белова",
        "phone": "+79009998877",
        "email_verified": "on",
        "is_active": "on",
        "is_staff": "on",
        "groups": [str(mod_group.pk)],
        "country": "RU",
        "city": "Санкт-Петербург",
        "birth_date": "1998-09-10",
        "gender": "female",
        "forehand": "left",
        "bio": "Люблю парный разряд",
        "telegram": "@annabelova",
        "whatsapp": "",
        "max_contact": "",
        "skill_level": SkillLevel.AMATEUR,
        "ntrp_level": "2.75",
        "total_points": "420",
        "hidden_rating": "415",
        "matches_played": "8",
        "matches_won": "5",
        "tennis_entry_level_set": "on",
        "is_verified": "on",
        "is_legend": "on",
    }
    resp = client.post(change_url, post_data, secure=True)
    assert resp.status_code == 302

    target_user.refresh_from_db()
    target_player.refresh_from_db()
    assert target_user.email == "after@example.test"
    assert target_user.first_name == "Анна-Мария"
    assert target_user.phone == "+79009998877"
    assert target_user.is_staff is True
    assert list(target_user.groups.values_list("name", flat=True)) == ["Модераторы"]
    assert target_player.city == "Санкт-Петербург"
    assert target_player.is_verified is True
    assert target_player.is_legend is True
    assert PlayerSportProfile.objects.filter(
        player=target_player, sport=Sport.PADEL
    ).exists()

    # Попытка суперадмина заблокировать сам себя отклоняется валидацией
    self_url = reverse("admin:users_player_change", args=[admin_player.pk])
    self_resp = client.post(
        self_url,
        {
            **_inline_management_payload(),
            "email": admin_user.email,
            "country": "RU",
            "skill_level": SkillLevel.NOVICE,
            "ntrp_level": "1.50",
            "total_points": "0",
            "hidden_rating": "0",
            "matches_played": "0",
            "matches_won": "0",
            # is_active намеренно не передан (снят чекбокс)
            "is_staff": "on",
            "is_superuser": "on",
        },
        secure=True,
    )
    assert self_resp.status_code == 200
    admin_user.refresh_from_db()
    assert admin_user.is_active is True


def test_staff_cannot_escalate_privileges_via_player_form(client: Client) -> None:
    """Обычный сотрудник с правом change_player не может выдать себе или другим права персонала/суперадмина."""
    staff_user = User.objects.create_user(email="moderator@example.test", is_staff=True)
    staff_user.user_permissions.add(
        Permission.objects.get(
            content_type__app_label="users", codename="change_player"
        ),
        Permission.objects.get(content_type__app_label="users", codename="view_player"),
    )
    victim_user = User.objects.create_user(email="regular@example.test")
    victim_player = Player.objects.create(user=victim_user)

    client.force_login(staff_user)
    resp = client.post(
        reverse("admin:users_player_change", args=[victim_player.pk]),
        {
            **_inline_management_payload(),
            "email": "regular@example.test",
            "is_active": "on",
            "is_staff": "on",
            "is_superuser": "on",
            "country": "RU",
            "skill_level": SkillLevel.NOVICE,
            "ntrp_level": "1.50",
            "total_points": "0",
            "hidden_rating": "0",
            "matches_played": "0",
            "matches_won": "0",
        },
        secure=True,
    )
    assert resp.status_code == 302
    victim_user.refresh_from_db()
    assert victim_user.is_staff is False
    assert victim_user.is_superuser is False


def test_password_change_redirects_back_to_player_card(client: Client) -> None:
    """После смены пароля администратор возвращается обратно в единую карточку игрока."""
    admin_user = User.objects.create_superuser(email="pw-admin@example.test")
    user = User.objects.create_user(email="pw-target@example.test")
    player = Player.objects.create(user=user)

    client.force_login(admin_user)
    pw_url = reverse("admin:auth_user_password_change", args=[user.pk])
    resp = client.post(
        pw_url,
        {"password1": "UpdatedPass!2026", "password2": "UpdatedPass!2026"},
        secure=True,
    )
    assert resp.status_code == 302
    assert resp["Location"] == reverse("admin:users_player_change", args=[player.pk])
    user.refresh_from_db()
    assert user.check_password("UpdatedPass!2026")


def test_player_card_displays_ntrp_payments_legal_and_matches(client: Client) -> None:
    """Единая карточка отображает сводку NTRP-теста, платежей, способов оплаты, согласий и матчей."""
    admin_user = User.objects.create_superuser(email="card-admin@example.test")
    user = User.objects.create_user(
        email="rich-player@example.test",
        first_name="Дмитрий",
        last_name="Волков",
        phone="+79165554433",
    )
    player = Player.objects.create(
        user=user, city="Новосибирск", birth_date=date(1992, 6, 1)
    )
    opponent = Player.objects.create(
        user=User.objects.create_user(
            email="rival@example.test", first_name="Олег", last_name="Титов"
        )
    )

    NtrpTestResult.objects.create(
        player=player,
        source=NtrpTestResult.Source.REGISTRATION,
        total_score=44,
        level=Decimal("3.50"),
        starting_points=650.0,
        applied_to_rating=True,
        answers=[
            {
                "index": 0,
                "question": "Опыт игры",
                "option_label": "Более 3 лет",
                "option_score": 5,
            }
        ],
    )
    SavedPaymentMethod.objects.create(
        user=user,
        payment_method_id="pm_test_123",
        card_last4="4242",
        card_network="MasterCard",
        is_active=True,
        is_default_for_subscriptions=True,
    )
    PaymentRecord.objects.create(
        user=user,
        payment_type="tournament",
        item_label="Кубок Сибири",
        amount=Decimal("2500.00"),
        status="succeeded",
    )
    LegalAcceptanceLog.objects.create(
        user=user,
        document_slug="offer",
        document_version="2026-01",
        source="registration",
        ip_address="127.0.0.1",
    )
    SocialIdentity.objects.create(user=user, provider="telegram", subject="tg_998877")
    Match.objects.create(
        match_type=Match.MatchType.SPARRING,
        player1=player,
        player2=opponent,
        status=Match.MatchStatus.COMPLETED,
        winner=player,
        player1_set1=6,
        player2_set1=4,
        player1_set2=6,
        player2_set2=2,
        completed_datetime=timezone.now(),
    )

    client.force_login(admin_user)
    resp = client.get(
        reverse("admin:users_player_change", args=[player.pk]), secure=True
    )
    assert resp.status_code == 200
    body = resp.content.decode("utf-8")

    assert "Дмитрий Волков" in body
    assert "Кубок Сибири" in body
    assert "4242" in body
    assert "Более 3 лет" in body
    assert "6:4, 6:2" in body
    assert "tg_998877" in body


def test_unlinked_system_account_conversion_and_cascade_deletion(
    client: Client,
) -> None:
    """Системный аккаунт виден в срезе «без анкеты», конвертируется в 1 клик и каскадно удаляется."""
    admin_user = User.objects.create_superuser(email="ops-admin@example.test")
    orphan = User.objects.create_user(
        email="donation-guest@example.test", first_name="Гость"
    )
    note = Notification.objects.create(user=orphan, message="Чек отправлен")
    now = timezone.now()
    Delivery.objects.create(
        user=orphan,
        notification=note,
        event_key="receipt",
        channel="email",
        available_at=now,
        expires_at=now + timedelta(days=1),
    )

    client.force_login(admin_user)

    # 1. Просмотр списка системных аккаунтов без анкеты
    list_resp = client.get(
        f"{reverse('admin:users_player_changelist')}?unlinked_accounts=1",
        secure=True,
    )
    assert list_resp.status_code == 200
    assert "donation-guest@example.test" in list_resp.content.decode("utf-8")

    # 2. Создание анкеты игрока в 1 клик
    convert_resp = client.post(
        reverse("admin:users_player_create_from_user", args=[orphan.pk]),
        secure=True,
    )
    assert convert_resp.status_code == 302
    created_player = Player.objects.get(user=orphan)
    assert convert_resp["Location"] == reverse(
        "admin:users_player_change", args=[created_player.pk]
    )

    # 3. Каскадное удаление из раздела «Игроки» удаляет и Player, и User, и историю уведомлений
    del_url = reverse("admin:users_player_delete", args=[created_player.pk])
    preview = client.get(del_url, secure=True)
    assert preview.status_code == 200
    assert not preview.context["perms_lacking"]

    del_resp = client.post(del_url, {"post": "yes"}, secure=True)
    assert del_resp.status_code == 302
    assert not Player.objects.filter(pk=created_player.pk).exists()
    assert not User.objects.filter(pk=orphan.pk).exists()
    assert not Notification.objects.filter(pk=note.pk).exists()


def test_changelist_search_used_countries_and_bulk_actions(client: Client) -> None:
    """Поиск по кириллице и телефону, компактный фильтр стран и массовые действия работают корректно."""
    admin_user = User.objects.create_superuser(email="list-admin@example.test")
    u1 = User.objects.create_user(
        email="kz-player@example.test",
        first_name="Арман",
        last_name="Ахметов",
        phone="+79381138222",
    )
    p1 = Player.objects.create(user=u1, country="KZ", city="Алматы", is_verified=False)

    client.force_login(admin_user)
    changelist_url = reverse("admin:users_player_changelist")

    # Поиск по номеру через восьмёрку и регистронезависимой кириллице
    search_resp = client.get(changelist_url, {"q": "ахметов 89381138222"}, secure=True)
    assert search_resp.status_code == 200
    html = search_resp.content.decode("utf-8")
    assert "kz-player@example.test" in html
    # В фильтре стран не должно быть неиспользуемых стран (например, Зимбабве)
    assert "Зимбабве" not in html
    assert "Казахстан" in html

    # Массовое подтверждение и блокировка аккаунта
    client.post(
        changelist_url,
        {
            "action": "action_verify_players",
            "_selected_action": [str(p1.pk)],
        },
        secure=True,
    )
    p1.refresh_from_db()
    assert p1.is_verified is True

    client.post(
        changelist_url,
        {
            "action": "action_block_accounts",
            "_selected_action": [str(p1.pk)],
        },
        secure=True,
    )
    u1.refresh_from_db()
    assert u1.is_active is False


def test_unsaved_changes_guard_assets_and_safe_save_redirect(client: Client) -> None:
    """Карточка подключает скрипт защиты несохранённых правок и безопасно перенаправляет при «Сохранить и перейти»."""
    admin_user = User.objects.create_superuser(email="unsaved-admin@example.test")
    user = User.objects.create_user(
        email="unsaved-player@example.test",
        first_name="Иван",
        last_name="Смирнов",
    )
    player = Player.objects.create(
        user=user,
        country="RU",
        city="Тула",
        skill_level=SkillLevel.NOVICE,
        ntrp_level=Decimal("1.50"),
    )

    client.force_login(admin_user)

    # 1. На страницах редактирования и создания подключён JS-модуль и скрытое поле редиректа
    change_url = reverse("admin:users_player_change", args=[player.pk])
    add_url = reverse("admin:users_player_add")
    for url in (change_url, add_url):
        get_resp = client.get(url, secure=True)
        assert get_resp.status_code == 200
        page_html = get_resp.content.decode("utf-8")
        assert "admin/js/users_player_admin.js" in page_html
        assert 'name="_unsaved_redirect_to"' in page_html

    # 2. При выборе «Сохранить и перейти» изменения сохраняются, а админ переходит по целевой ссылке
    target_internal_url = reverse("admin:users_playercrm_changelist")
    save_and_leave_resp = client.post(
        change_url,
        {
            **_inline_management_payload(),
            "_save": "Сохранить",
            "_unsaved_redirect_to": target_internal_url,
            "email": "unsaved-player@example.test",
            "first_name": "Иван",
            "last_name": "Смирнов",
            "is_active": "on",
            "country": "RU",
            "city": "Воронеж",
            "skill_level": SkillLevel.AMATEUR,
            "ntrp_level": "2.50",
            "total_points": "300",
            "hidden_rating": "300",
            "matches_played": "0",
            "matches_won": "0",
        },
        secure=True,
    )
    assert save_and_leave_resp.status_code == 302
    assert save_and_leave_resp["Location"] == target_internal_url
    player.refresh_from_db()
    assert player.city == "Воронеж"
    assert player.skill_level == SkillLevel.AMATEUR

    # 3. Внешний (недоверенный) URL в _unsaved_redirect_to блокируется (защита от Open Redirect)
    evil_resp = client.post(
        change_url,
        {
            **_inline_management_payload(),
            "_save": "Сохранить",
            "_unsaved_redirect_to": "https://evil.example/phish",
            "email": "unsaved-player@example.test",
            "first_name": "Иван",
            "last_name": "Смирнов",
            "is_active": "on",
            "country": "RU",
            "city": "Липецк",
            "skill_level": SkillLevel.AMATEUR,
            "ntrp_level": "2.50",
            "total_points": "300",
            "hidden_rating": "300",
            "matches_played": "0",
            "matches_won": "0",
        },
        secure=True,
    )
    assert evil_resp.status_code == 302
    assert evil_resp["Location"] == reverse("admin:users_player_changelist")
    player.refresh_from_db()
    assert player.city == "Липецк"

    # 4. На форме создания нового игрока «Сохранить и перейти» также создаёт игрока и ведёт по ссылке
    add_redirect_resp = client.post(
        add_url,
        {
            **_inline_management_payload(),
            "_save": "Сохранить",
            "_unsaved_redirect_to": target_internal_url,
            "email": "created-on-leave@example.test",
            "password1": "StrongPass!2026",
            "password2": "StrongPass!2026",
            "first_name": "Павел",
            "last_name": "Морозов",
            "is_active": "on",
            "country": "RU",
            "city": "Тверь",
            "skill_level": SkillLevel.NOVICE,
            "ntrp_level": "1.50",
            "total_points": "0",
            "hidden_rating": "0",
            "matches_played": "0",
            "matches_won": "0",
        },
        secure=True,
    )
    assert add_redirect_resp.status_code == 302
    assert add_redirect_resp["Location"] == target_internal_url
    assert Player.objects.filter(user__email="created-on-leave@example.test").exists()
