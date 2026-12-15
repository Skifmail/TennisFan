"""Срок 48 часов у откликов на парный, командный и детский спарринг."""

from datetime import date, timedelta

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.utils import timezone

from apps.juniors.models import (
    ChildProfile,
    GuardianLink,
    JuniorSparringRequest,
    JuniorSparringResponse,
)
from apps.juniors.sparring import (
    accept_response,
    create_sparring_request,
    expire_due_junior_sparring_responses,
    respond_to_sparring,
)
from apps.sparring.doubles_services import (
    accept_join_request,
    create_doubles_request,
    create_join_request,
    expire_due_doubles_join_requests,
)
from apps.sparring.models import (
    DoublesJoinRequest,
    DoublesJoinRequestStatus,
    TeamSide,
)
from apps.sparring.services import SPARRING_CONFIRMATION_HOURS
from apps.users.models import Notification
from tests.support.factories import make_player, make_subscription, make_user

pytestmark = pytest.mark.django_db


def test_join_request_gets_same_48_hours_as_singles() -> None:
    """Отклик на парный спарринг получает тот же срок ответа, что и одиночный."""
    author = make_player(email_suffix="expiry-author")
    opponent = make_player(email_suffix="expiry-opponent")
    request = create_doubles_request(created_by=author, partner=None)

    join = create_join_request(
        match_request_id=request.pk,
        created_by=opponent,
        target_side=TeamSide.OPPONENT[0],
        players=[opponent],
    )

    assert join.expires_at is not None
    hours = (join.expires_at - join.created_at).total_seconds() / 3600
    assert round(hours) == SPARRING_CONFIRMATION_HOURS


def test_expired_join_request_is_not_accepted_and_reopens_submission() -> None:
    """Просроченный отклик нельзя принять, но можно отправить снова."""
    author = make_player(email_suffix="expiry-author-2")
    opponent = make_player(email_suffix="expiry-opponent-2")
    request = create_doubles_request(created_by=author, partner=None)
    join = create_join_request(
        match_request_id=request.pk,
        created_by=opponent,
        target_side=TeamSide.OPPONENT[0],
        players=[opponent],
    )
    DoublesJoinRequest.objects.filter(pk=join.pk).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )

    with pytest.raises(ValueError):
        accept_join_request(
            match_request_id=request.pk,
            join_request_id=join.pk,
            accepted_by=author,
        )

    assert expire_due_doubles_join_requests() == 1
    join.refresh_from_db()
    assert join.status == DoublesJoinRequestStatus.EXPIRED

    renewed = create_join_request(
        match_request_id=request.pk,
        created_by=opponent,
        target_side=TeamSide.OPPONENT[0],
        players=[opponent],
    )
    assert renewed.status == DoublesJoinRequestStatus.PENDING
    assert renewed.pk != join.pk


def test_expire_command_marks_doubles_join_and_notifies_respondent() -> None:
    """Команда помечает истёкшие отклики и сообщает об этом откликнувшемуся."""
    author = make_player(email_suffix="expiry-author-3")
    opponent = make_player(email_suffix="expiry-opponent-3")
    request = create_doubles_request(created_by=author, partner=None)
    join = create_join_request(
        match_request_id=request.pk,
        created_by=opponent,
        target_side=TeamSide.OPPONENT[0],
        players=[opponent],
    )
    DoublesJoinRequest.objects.filter(pk=join.pk).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )

    expired = expire_due_doubles_join_requests()

    assert expired == 1
    join.refresh_from_db()
    assert join.status == DoublesJoinRequestStatus.EXPIRED
    assert Notification.objects.filter(
        user=opponent.user, event_key="sparring.doubles_join_requested"
    ).exists()


def test_respond_command_expires_doubles_and_junior_responses() -> None:
    """Общая cron-команда закрывает просроченные отклики всех форматов."""
    author = make_player(email_suffix="expiry-author-4")
    opponent = make_player(email_suffix="expiry-opponent-4")
    request = create_doubles_request(created_by=author, partner=None)
    join = create_join_request(
        match_request_id=request.pk,
        created_by=opponent,
        target_side=TeamSide.OPPONENT[0],
        players=[opponent],
    )
    DoublesJoinRequest.objects.filter(pk=join.pk).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )

    parent_user = make_user(email="expiry-parent@junior.test")
    make_subscription(
        parent_user,
        tier_name="expiry-junior-tier",
        tier_kwargs={"has_sparring": True},
    )
    child = ChildProfile.objects.create(
        first_name="Анна",
        last_name="Иванова",
        birth_date=date(2018, 5, 10),
        city="Москва",
        gender="female",
        ball="red",
        status=ChildProfile.Status.ACTIVE,
    )
    GuardianLink.objects.create(
        child=child,
        user=parent_user,
        relation=GuardianLink.Relation.PARENT,
        status=GuardianLink.Status.VERIFIED,
        verified_at=timezone.now(),
    )
    sparring = create_sparring_request(
        actor=parent_user,
        child_id=child.pk,
        data={
            "city": "Москва",
            "description": "Игра на красном мяче.",
            "partner_kind": JuniorSparringRequest.PartnerKind.ANY,
            "gender_preference": JuniorSparringRequest.GenderPreference.OPEN,
        },
    )
    adult = make_player(email_suffix="expiry-junior-adult")
    make_subscription(
        adult.user,
        tier_name="expiry-junior-adult-tier",
        tier_kwargs={"has_sparring": True},
    )
    response = respond_to_sparring(actor=adult.user, request_id=sparring.pk)
    JuniorSparringResponse.objects.filter(pk=response.pk).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )

    call_command("process_sparring_responses")

    join.refresh_from_db()
    response.refresh_from_db()
    assert join.status == DoublesJoinRequestStatus.EXPIRED
    assert response.status == JuniorSparringResponse.Status.EXPIRED


def test_junior_response_gets_48_hours_and_expires() -> None:
    """Отклик на детский спарринг действует 48 часов и не согласуется после срока."""
    parent_user = make_user(email="expiry-parent-2@junior.test")
    make_subscription(
        parent_user,
        tier_name="expiry-junior-tier-2",
        tier_kwargs={"has_sparring": True},
    )
    child = ChildProfile.objects.create(
        first_name="Мария",
        last_name="Петрова",
        birth_date=date(2017, 3, 12),
        city="Москва",
        gender="female",
        ball="orange",
        status=ChildProfile.Status.ACTIVE,
    )
    GuardianLink.objects.create(
        child=child,
        user=parent_user,
        relation=GuardianLink.Relation.PARENT,
        status=GuardianLink.Status.VERIFIED,
        verified_at=timezone.now(),
    )
    sparring = create_sparring_request(
        actor=parent_user,
        child_id=child.pk,
        data={
            "city": "Москва",
            "description": "Игра на оранжевом мяче.",
            "partner_kind": JuniorSparringRequest.PartnerKind.ANY,
            "gender_preference": JuniorSparringRequest.GenderPreference.OPEN,
        },
    )
    adult = make_player(email_suffix="expiry-junior-adult-2")
    make_subscription(
        adult.user,
        tier_name="expiry-junior-adult-tier-2",
        tier_kwargs={"has_sparring": True},
    )

    response = respond_to_sparring(actor=adult.user, request_id=sparring.pk)

    assert response.expires_at is not None
    hours = (response.expires_at - timezone.now()).total_seconds() / 3600
    assert 47 <= hours <= SPARRING_CONFIRMATION_HOURS

    JuniorSparringResponse.objects.filter(pk=response.pk).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )
    with pytest.raises(ValidationError):
        accept_response(actor=parent_user, response_id=response.pk)

    assert expire_due_junior_sparring_responses() == 1
    response.refresh_from_db()
    assert response.status == JuniorSparringResponse.Status.EXPIRED
