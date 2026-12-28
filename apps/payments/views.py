from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from functools import partial
from math import ceil
from typing import TYPE_CHECKING, cast
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from loguru import logger as payment_log

from apps.core.models import LegalAcceptanceLog
from apps.legal.utils import get_legal_document_version
from apps.subscriptions.models import SubscriptionTier, UserSubscription
from apps.subscriptions.purchase import (
    FIRST_OFFER_KEY,
    REFUND_REQUIRED_KEY,
    activate_paid_subscription,
    get_carried_time,
)
from apps.subscriptions.utils import get_subscription_purchase_amount
from apps.tournaments.entry_payment import (
    cancel_pending_entry_invoice,
    close_expected_onsite_payments,
    get_registration_closed_reason,
    get_tournament_entry_amount,
    has_onsite_payment,
    has_received_entry_payment,
    user_is_registered,
)
from apps.tournaments.models import Tournament, TournamentPostpaymentInvoice
from apps.tournaments.postpayment import (
    finalize_postpayment_window,
    get_pending_postpayment_invoices,
)
from apps.users.models import User

from .amounts import parse_donation_amount
from .forms import DonateForm
from .models import PaymentRecord, SavedPaymentMethod
from .yookassa_client import (
    create_payment,
    create_payment_with_credentials,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from apps.clubs.models import ClubMemberBalanceTransaction, ClubPlayerPlan


def _get_request_ip(request: HttpRequest) -> str | None:
    forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR", "").strip()
    if forwarded_for:
        return forwarded_for.split(",")[0].strip() or None
    remote_addr = request.META.get("REMOTE_ADDR", "").strip()
    return remote_addr or None


def _get_or_create_donation_guest_user() -> AbstractBaseUser:
    default_from = (getattr(settings, "DEFAULT_FROM_EMAIL", None) or "").strip()
    if "@" in default_from:
        domain = default_from.split("@", 1)[1].strip()
    else:
        domain = "tennisfan.ru"
    guest_email = f"donation-guest@{domain}".strip().lower()

    user_model = get_user_model()
    try:
        return cast(AbstractBaseUser, user_model.objects.get(email=guest_email))
    except user_model.DoesNotExist:
        pass

    password = secrets.token_urlsafe(32)
    try:
        created = user_model.objects.create_user(
            email=guest_email,
            password=password,
            first_name="Гость",
            last_name="Донат",
        )
        return cast(AbstractBaseUser, created)
    except IntegrityError:
        # Гонка при одновременной оплате: кто-то успел создать запись раньше.
        return cast(AbstractBaseUser, user_model.objects.get(email=guest_email))


def _get_item_label(payment_type: str, item_id: str) -> str:
    if payment_type == "subscription":
        try:
            tier = SubscriptionTier.objects.filter(pk=int(item_id)).first()
        except (TypeError, ValueError):
            tier = None
        if tier is None:
            return "Подписка"
        return cast(str, tier.get_name_display())

    if payment_type == "club_plan":
        try:
            from apps.clubs.models import ClubPlayerPlan

            plan = (
                ClubPlayerPlan.objects.select_related("club")
                .filter(pk=int(item_id))
                .first()
            )
        except (TypeError, ValueError):
            plan = None
        if plan is None:
            return "Тариф клуба"
        return cast(str, f"{plan.club.name}: {plan.name}")

    if payment_type == "club_fee":
        return "Членский взнос клуба"

    if payment_type == "tournament":
        try:
            tournament = (
                Tournament.objects.select_related("club")
                .filter(pk=int(item_id))
                .first()
            )
        except (TypeError, ValueError):
            tournament = None
        if tournament is None:
            return "Турнир"
        if tournament.club_id:
            return cast(str, f"{tournament.club.name}: {tournament.name}")
        return cast(str, tournament.name)

    if payment_type == "donation":
        return "Поддержка проекта"

    return "Оплата"


def _get_tournament_club_member(user, tournament: Tournament):
    if not getattr(user, "is_authenticated", False) or not tournament.club_id:
        return None

    from apps.clubs.models import ClubMember, ClubMemberStatus

    return (
        ClubMember.objects.select_related("club")
        .filter(
            user=user,
            club_id=tournament.club_id,
            status=ClubMemberStatus.ACTIVE,
        )
        .first()
    )


def _get_discounted_tournament_entry_fee(
    request: HttpRequest,
    tournament: Tournament,
) -> Decimal:
    """Рассчитать ту же сумму взноса, что и при выборе оплаты на площадке."""
    if request.user.is_authenticated:
        return get_tournament_entry_amount(tournament, cast(User, request.user))
    return Decimal(tournament.entry_fee or 0)


def _tournament_payment_unavailable_reason(
    tournament: Tournament,
    user: User,
    invoice: TournamentPostpaymentInvoice | None,
) -> str | None:
    """Проверить допустимость нового платежа до резервирования денег и обращения в шлюз."""
    if tournament.status in ("cancelled", "completed"):
        return "Оплата недоступна: турнир отменён или завершён."
    if has_received_entry_payment(tournament, user):
        return "Взнос уже оплачен. Повторная оплата не нужна."
    if tournament.registration_coverages.filter(user=user).exists():
        return "Участие уже покрыто тарифом или FT. Повторная оплата не нужна."
    if invoice is not None:
        now = timezone.now()
        started_at = tournament.postpayment_window_started_at
        if (
            not tournament.allow_postpayment
            or tournament.bracket_generated
            or started_at is None
            or started_at > now
        ):
            return "Окно постоплаты ещё не открыто или уже завершено."
        if (
            invoice.tournament_id != tournament.pk
            or invoice.user_id != user.pk
            or not user_is_registered(tournament, user)
        ):
            return "Счёт недействителен: участник не зарегистрирован в этом турнире."
        if has_onsite_payment(tournament, user):
            return "Вы выбрали оплату на корте. Онлайн-счёт постоплаты больше не действует."
        if invoice.status != TournamentPostpaymentInvoice.Status.PENDING:
            return "Срок этого счёта истёк или счёт уже закрыт."
        return None
    if tournament.allow_postpayment:
        return (
            "Постоплата доступна только по счёту после открытия её окна. "
            "До этого платить не нужно."
        )
    if not user_is_registered(tournament, user):
        closed_reason = get_registration_closed_reason(tournament)
        if closed_reason:
            return closed_reason
        # Оплата регистрирует игрока, поэтому допуск проверяется теми же правилами.
        from apps.tournaments.views import _check_user_can_register_for_tournament

        _, reason = _check_user_can_register_for_tournament(user, tournament)
        return reason
    return None


def _get_balance_transaction_by_id(
    transaction_id_raw: str,
) -> ClubMemberBalanceTransaction | None:
    """Найти и заблокировать финансовую операцию внутри транзакции финализации."""
    try:
        transaction_id = int(str(transaction_id_raw or "").strip())
    except (TypeError, ValueError):
        return None

    if transaction_id <= 0:
        return None

    from apps.clubs.models import ClubMemberBalanceTransaction

    return cast(
        ClubMemberBalanceTransaction | None,
        ClubMemberBalanceTransaction.objects.select_for_update()
        .select_related("member")
        .filter(pk=transaction_id)
        .first(),
    )


def _confirm_tournament_balance_payment(
    record: PaymentRecord, tournament: Tournament
) -> None:
    """Подтвердить только принадлежащий этому пользователю и турниру резерв баланса."""
    from apps.clubs.finance_services import confirm_reserved_balance
    from apps.clubs.models import ClubMemberBalanceTransaction

    metadata = record.metadata or {}
    transaction_id_raw = str(metadata.get("balance_transaction_id") or "")
    try:
        balance_amount = Decimal(str(metadata.get("balance_amount") or "0"))
    except (ArithmeticError, ValueError) as exc:
        raise ValueError("Некорректная сумма резерва клубного баланса.") from exc
    if not balance_amount.is_finite() or balance_amount < 0:
        raise ValueError("Некорректная сумма резерва клубного баланса.")
    if not transaction_id_raw and balance_amount == 0:
        return
    reserved = _get_balance_transaction_by_id(transaction_id_raw)
    if (
        reserved is None
        or not tournament.club_id
        or reserved.club_id != tournament.club_id
        or reserved.member.club_id != tournament.club_id
        or reserved.member.user_id != record.user_id
        or reserved.direction != ClubMemberBalanceTransaction.Direction.DEBIT
        or reserved.source != ClubMemberBalanceTransaction.Source.TOURNAMENT_PAYMENT
        or reserved.reference != f"tournament:{tournament.pk}"
        or reserved.amount != balance_amount
        or balance_amount <= 0
        or reserved.status
        not in (
            ClubMemberBalanceTransaction.Status.PENDING,
            ClubMemberBalanceTransaction.Status.COMPLETED,
        )
    ):
        raise ValueError("Платежу не принадлежит действующий резерв клубного баланса.")
    confirm_reserved_balance(reserved)


def _log_offer_acceptance(
    request: HttpRequest,
    *,
    user,
    payment_type: str,
    item_id: str,
    payment_id: str,
) -> None:
    LegalAcceptanceLog.objects.create(
        user=user,
        document_slug="offer",
        document_version=get_legal_document_version("offer"),
        source="payment",
        ip_address=_get_request_ip(request),
        user_agent=request.META.get("HTTP_USER_AGENT", "").strip(),
        metadata={
            "payment_type": payment_type,
            "item_id": item_id,
            "payment_id": payment_id,
        },
    )


def _create_payment_record(
    *,
    user,
    payment_type: str,
    item_id: str,
    amount_str: str,
    payment_id: str,
    autopay_enabled: bool,
    status: str = "succeeded",
    is_recurring: bool = False,
    metadata: dict | None = None,
) -> None:
    try:
        amount = Decimal(amount_str)
    except Exception:
        amount = Decimal("0")

    PaymentRecord.objects.update_or_create(
        user=user,
        yookassa_payment_id=payment_id,
        defaults={
            "payment_type": payment_type or PaymentRecord.PaymentType.DONATION,
            "item_id": item_id,
            "item_label": _get_item_label(payment_type, item_id),
            "amount": amount,
            "status": status,
            "is_recurring": is_recurring,
            "autopay_enabled": autopay_enabled,
            "metadata": metadata or {},
        },
    )


def _is_offer_accepted(request: HttpRequest) -> bool:
    """Проверяет, подтверждена ли оферта в POST-форме оплаты.

    Args:
        request (HttpRequest): Текущий HTTP-запрос.

    Returns:
        bool: ``True``, если чекбокс акцепта оферты установлен.
    """
    raw = str(request.POST.get("offer_accepted", "")).strip().lower()
    return raw in {"1", "true", "on", "yes"}


def _build_preview_redirect(request: HttpRequest, payment_type: str | None):
    """Вернуть redirect на страницу предпросмотра с восстановлением параметров платежа.

    Args:
        request (HttpRequest): Текущий HTTP-запрос.
        payment_type (str | None): Тип платежа (subscription, tournament, donation).

    Returns:
        HttpResponse: Перенаправление на страницу предпросмотра платежа.
    """
    params: dict[str, str] = {}
    if payment_type:
        params["type"] = payment_type

    # subscription / club_plan / tournament
    item_id = request.POST.get("id") or request.GET.get("id")
    if item_id:
        params["id"] = str(item_id)
    invoice_id = request.POST.get("invoice") or request.GET.get("invoice")
    if invoice_id:
        params["invoice"] = str(invoice_id)
    next_url = request.POST.get("next") or request.GET.get("next")
    if next_url:
        params["next"] = str(next_url)

    # donation
    amount = request.POST.get("amount")
    if amount:
        params["amount"] = str(amount)
    comment = request.POST.get("comment")
    if comment:
        params["comment"] = str(comment)
    name_or_email = request.POST.get("name_or_email")
    if name_or_email:
        params["name_or_email"] = str(name_or_email)

    base_url = reverse("payment_preview")
    query_string = urlencode(params)
    return redirect(f"{base_url}?{query_string}" if query_string else base_url)


def _get_tier_change_details(
    user: User, tier: SubscriptionTier
) -> list[tuple[str, str]]:
    """Показать до оплаты, сколько дней прежнего тарифа перейдёт в новый."""
    subscription = UserSubscription.objects.filter(user=user).first()
    if subscription is None or subscription.tier_id == tier.pk:
        return []
    now = timezone.now()
    if subscription.end_date is None or subscription.end_date <= now:
        return []
    city = getattr(getattr(user, "player", None), "city", None) or ""
    one_day = timedelta(days=1)
    carried_days = ceil(get_carried_time(subscription, tier, city, now) / one_day)
    remaining_days = ceil((subscription.end_date - now) / one_day)
    return [
        (
            f"Остаток тарифа «{subscription.tier.get_name_display()}»",
            f"{remaining_days} дн. → {carried_days} дн. нового тарифа",
        )
    ]


def donate_view(request: HttpRequest) -> HttpResponse:
    """Страница доната — доступна всем пользователям.

    Args:
        request (HttpRequest): Текущий HTTP-запрос.

    Returns:
        HttpResponse: HTML-страница с формой доната.
    """
    if request.method == "POST":
        form = DonateForm(request.POST, user=request.user)
        if form.is_valid():
            params = {
                "type": "donation",
                "amount": form.cleaned_data["amount"],
                "comment": form.cleaned_data.get("comment", ""),
            }
            # Добавляем имя/email если указано
            name_or_email = form.cleaned_data.get("name_or_email", "").strip()
            if name_or_email:
                params["name_or_email"] = name_or_email
            base_url = reverse("payment_preview")
            query_string = urlencode(params)
            return redirect(f"{base_url}?{query_string}")
    else:
        form = DonateForm(user=request.user)
        # Если пользователь авторизован, предзаполняем имя/email
        if request.user.is_authenticated:
            if request.user.get_full_name():
                form.fields["name_or_email"].initial = request.user.get_full_name()
            elif request.user.email:
                form.fields["name_or_email"].initial = request.user.email

    return render(request, "payments/donate.html", {"form": form})


def payment_preview(request: HttpRequest) -> HttpResponse:
    """Предпросмотр платежа перед переходом на форму ЮKassa.

    Для доната страница доступна всем пользователям, для подписок и турниров
    требуется авторизация.

    Args:
        request (HttpRequest): Текущий HTTP-запрос.

    Returns:
        HttpResponse: HTML-страница с деталями платежа и кнопкой перехода к оплате.
    """
    payment_type = request.GET.get("type")

    # Для подписок и турниров требуется авторизация
    if (
        payment_type in ("subscription", "club_plan", "tournament")
        and not request.user.is_authenticated
    ):
        from django.conf import settings

        messages.info(request, "Для оплаты необходимо зарегистрироваться.")
        login_url = getattr(settings, "LOGIN_URL", "login")
        next_url = request.get_full_path()
        return redirect(f"{reverse(login_url)}?next={next_url}")

    context = {}

    if payment_type == "subscription":
        tier_id = request.GET.get("id")
        tier = get_object_or_404(SubscriptionTier, pk=tier_id)
        amount, first_time_one_ruble = get_subscription_purchase_amount(
            request.user, tier
        )
        details = [
            ("Тариф", tier.get_name_display()),
            ("Срок действия", tier.duration_label),
        ]
        if first_time_one_ruble:
            details.append(("Акция", "Первая подписка за 1 ₽"))
        details.extend(_get_tier_change_details(cast(User, request.user), tier))
        context = {
            "title": f"Подписка: {tier.get_name_display()}",
            "description": "Подписка на сервис TennisFan",
            "amount": amount,
            "amount_value": f"{amount:.2f}",
            "item_id": tier.id,
            "details": details,
        }

    elif payment_type == "club_plan":
        try:
            plan_id = int(str(request.GET.get("id") or "").strip())
        except (TypeError, ValueError) as err:
            raise Http404("Unknown club plan") from err
        next_url = request.GET.get("next", "").strip()
        redirect_url = reverse(
            "clubs:my_plan_payment_preview",
            kwargs={"plan_id": plan_id},
        )
        if next_url:
            redirect_url = f"{redirect_url}?{urlencode({'next': next_url})}"
        return redirect(redirect_url)

    elif payment_type == "tournament":
        # В HTML писем ``&`` пишется как ``&amp;``; при копировании в адресную
        # строку «как есть» Django видит ключи ``amp;id`` / ``amp;invoice``.
        tournament_id_raw = (
            request.GET.get("id") or request.GET.get("amp;id") or ""
        ).strip()
        invoice_id_raw = (
            request.GET.get("invoice") or request.GET.get("amp;invoice") or ""
        ).strip()
        try:
            tournament_id = int(tournament_id_raw)
        except (TypeError, ValueError) as err:
            raise Http404("Турнир не указан или ссылка повреждена") from err
        tournament = get_object_or_404(
            Tournament.objects.select_related("club"),
            pk=tournament_id,
        )
        invoice = None
        if invoice_id_raw:
            try:
                invoice_pk = int(invoice_id_raw)
            except (TypeError, ValueError):
                messages.error(request, "Ссылка на постоплату недействительна.")
                return redirect("tournament_detail", slug=tournament.slug)
            invoice = (
                TournamentPostpaymentInvoice.objects.select_related(
                    "tournament", "user"
                )
                .filter(pk=invoice_pk, tournament=tournament)
                .first()
            )
            if invoice is None:
                messages.error(request, "Ссылка на постоплату недействительна.")
                return redirect("tournament_detail", slug=tournament.slug)
            is_staff_user = getattr(request.user, "is_staff", False) or getattr(
                request.user, "is_superuser", False
            )
            if not is_staff_user and invoice.user_id != request.user.pk:
                messages.error(request, "Ссылка на постоплату недействительна.")
                return redirect("tournament_detail", slug=tournament.slug)
            if invoice.status == TournamentPostpaymentInvoice.Status.PAID:
                messages.info(request, "Этот взнос уже оплачен.")
                return redirect("tournament_detail", slug=tournament.slug)
            if invoice.status != TournamentPostpaymentInvoice.Status.PENDING:
                messages.error(request, "Этот инвойс постоплаты недоступен для оплаты.")
                return redirect("tournament_detail", slug=tournament.slug)
        payment_user = invoice.user if invoice is not None else cast(User, request.user)
        unavailable_reason = _tournament_payment_unavailable_reason(
            tournament, payment_user, invoice
        )
        if unavailable_reason:
            messages.info(request, unavailable_reason)
            return redirect("tournament_detail", slug=tournament.slug)
        next_url = request.GET.get("next", "").strip()
        tournament_member = _get_tournament_club_member(request.user, tournament)

        if (
            tournament.club_id
            and not (
                getattr(request.user, "is_staff", False)
                or getattr(request.user, "is_superuser", False)
            )
            and tournament_member is None
        ):
            messages.error(
                request,
                "Оплата клубного турнира доступна только активным участникам клуба.",
            )
            return redirect("tournament_detail", slug=tournament.slug)

        # Админ не платит за обычную регистрацию — но ссылку постоплаты
        # (с invoice) можно открыть для проверки страницы оплаты.
        if (
            invoice is None
            and request.user.is_authenticated
            and (
                getattr(request.user, "is_staff", False)
                or getattr(request.user, "is_superuser", False)
            )
        ):
            messages.success(
                request,
                "Регистрация без оплаты.",
            )
            params = {"type": "tournament", "id": tournament.id}
            if next_url:
                params["next"] = next_url
            success_url = reverse("payment_success") + "?" + urlencode(params)
            return redirect(success_url)

        # Calculate price (handle discount if user has subscription)
        raw_entry_fee: Decimal = tournament.entry_fee or Decimal("0")
        entry_fee = (
            invoice.amount
            if invoice is not None
            else _get_discounted_tournament_entry_fee(request, tournament)
        )
        discount: Decimal = Decimal("0")
        if (
            invoice is None
            and not tournament.club_id
            and request.user.is_authenticated
            and hasattr(request.user, "subscription")
            and request.user.subscription.is_valid()
        ):
            discount_percent = (
                request.user.subscription.tier.one_day_tournament_discount
            )
            if discount_percent > 0:
                discount = raw_entry_fee * (Decimal(discount_percent) / 100)

        discount_int = int(discount) if discount else 0
        balance_available = Decimal("0.00")
        balance_to_apply = Decimal("0.00")
        external_amount_due = entry_fee
        if tournament_member is not None:
            from apps.clubs.finance_services import calculate_balance_payment_breakdown

            breakdown = calculate_balance_payment_breakdown(
                tournament_member, entry_fee
            )
            balance_available = breakdown.balance_available
            balance_to_apply = breakdown.balance_to_apply
            external_amount_due = breakdown.external_amount_due

        if tournament.club_id and external_amount_due > 0:
            from apps.clubs.views.helpers import _get_club_payment_settings

            payment_settings = _get_club_payment_settings(tournament.club)
            if payment_settings is None:
                messages.error(
                    request,
                    "Клуб ещё не подключил свою YooKassa. Онлайн-оплата турнира временно недоступна.",
                )
                return redirect("tournament_detail", slug=tournament.slug)

        can_switch_to_onsite = bool(
            invoice is not None
            and tournament.allow_onsite_payment
            and tournament.allow_postpayment
            and not tournament.bracket_generated
            and tournament.status not in ("cancelled", "completed")
            and invoice.user_id == request.user.pk
            and not has_onsite_payment(tournament, cast(User, request.user))
        )
        onsite_switch_url = (
            reverse("tournament_postpayment_onsite", kwargs={"slug": tournament.slug})
            if can_switch_to_onsite
            else ""
        )

        context = {
            "title": (
                f"Турнир клуба: {tournament.name}"
                if tournament.club_id
                else f"Турнир: {tournament.name}"
            ),
            "description": (
                f"Вступительный взнос за участие в турнире клуба «{tournament.club.name}»."
                if tournament.club_id
                else (
                    "Взнос за участие в турнире "
                    f"{tournament.get_city_display() if hasattr(tournament, 'get_city_display') else tournament.city}"
                )
            ),
            "amount": entry_fee,
            "amount_value": f"{entry_fee:.2f}",
            "item_id": tournament.id,
            "payment_next_url": next_url,
            "invoice_id": invoice.id if invoice else "",
            "can_switch_to_onsite": can_switch_to_onsite,
            "onsite_switch_url": onsite_switch_url,
            "details": [
                *([("Клуб", tournament.club.name)] if tournament.club_id else []),
                ("Турнир", tournament.name),
                ("Дата", tournament.start_date),
                ("Населённый пункт", tournament.city),
                *(
                    [("Получатель", f"{tournament.club.name} · YooKassa клуба")]
                    if tournament.club_id
                    else []
                ),
                ("Скидка", f"{discount_int} ₽" if discount_int else "Нет"),
                (
                    "Спишется с баланса",
                    f"{balance_to_apply} ₽" if balance_to_apply > 0 else "0 ₽",
                ),
            ],
            "balance_available": balance_available,
            "balance_to_apply": balance_to_apply,
            "external_amount_due": external_amount_due,
            **(
                {"is_club_panel": True, "club": tournament.club}
                if tournament_member is not None
                else {}
            ),
        }

    elif payment_type == "donation":
        comment = request.GET.get("comment", "")
        name_or_email = request.GET.get("name_or_email", "")

        amount_decimal = parse_donation_amount(request.GET.get("amount"))
        if amount_decimal is None:
            messages.warning(request, "Укажите сумму для доната.")
            return redirect(reverse("donate"))

        amount_value = f"{amount_decimal:.2f}"
        details = [("Тип", "Донат"), ("Сумма", f"{amount_decimal} ₽")]
        if name_or_email:
            details.append(("Имя/Email", name_or_email))
        if comment:
            details.append(("Комментарий", comment))
        else:
            details.append(("Комментарий", "Нет комментария"))

        context = {
            "title": "Поддержка проекта (Донат)",
            "description": "Добровольный взнос на развитие проекта",
            "amount": amount_decimal,
            "amount_value": amount_value,
            "comment": comment,
            "name_or_email": name_or_email,
            "details": details,
        }

    else:
        raise Http404("Unknown payment type")

    context["payment_type"] = payment_type
    context["process_url"] = reverse("payment_process")
    context.setdefault("external_amount_due", context.get("amount"))

    return render(request, "payments/preview.html", context)


def payment_process(request: HttpRequest) -> HttpResponse:
    """Создание платежа в ЮKassa и редирект на страницу оплаты.

    Для доната доступно всем пользователям, для подписок и турниров требуется
    авторизация. Здесь же обрабатывается акцепт оферты и, для подписок,
    выбор опции сохранения карты для автопродления.

    Args:
        request (HttpRequest): Текущий HTTP-запрос.

    Returns:
        HttpResponse: Редирект либо обратно на предпросмотр, либо на форму оплаты.
    """
    payment_type = request.POST.get("type") or request.GET.get("type")

    if payment_type == "club_plan":
        try:
            plan_id = int(
                str(request.POST.get("id") or request.GET.get("id") or "").strip()
            )
        except (TypeError, ValueError):
            plan_id = None
        if plan_id is not None:
            return redirect("clubs:my_plan_payment_preview", plan_id=plan_id)
        return redirect("clubs:my_plan_change")

    # Для подписок и турниров требуется авторизация
    if (
        payment_type in ("subscription", "club_plan", "tournament")
        and not request.user.is_authenticated
    ):
        messages.info(request, "Для оплаты необходимо зарегистрироваться.")
        login_url = getattr(settings, "LOGIN_URL", "login")
        next_url = request.get_full_path()
        return redirect(f"{reverse(login_url)}?next={next_url}")

    # Server-side проверка акцепта оферты (нельзя полагаться только на required в HTML)
    if request.method == "POST" and not _is_offer_accepted(request):
        messages.error(
            request,
            "Для продолжения оплаты необходимо подтвердить согласие с условиями Публичной оферты.",
        )
        return _build_preview_redirect(request, payment_type)

    if request.method != "POST":
        return _build_preview_redirect(request, payment_type)

    tournament = None
    postpayment_invoice = None
    tournament_member = None
    balance_transaction = None
    club_payment_settings = None
    club_payment_secret = ""

    # Из браузера сумму берём только для доната: остальные цены считает сервер.
    amount_decimal = Decimal("0")
    is_first_offer = False
    if payment_type == "donation":
        amount_decimal = parse_donation_amount(request.POST.get("amount")) or Decimal(
            "0"
        )
    elif payment_type == "subscription":
        tier_id = (request.POST.get("id") or "").strip()
        purchased_tier = (
            SubscriptionTier.objects.filter(pk=int(tier_id)).first()
            if tier_id.isdecimal()
            else None
        )
        if purchased_tier is None:
            messages.error(request, "Тариф не найден. Выберите подписку ещё раз.")
            return redirect("pricing")
        amount_decimal, is_first_offer = get_subscription_purchase_amount(
            request.user, purchased_tier
        )

    if payment_type == "tournament":
        invoice_id_raw = (request.POST.get("invoice") or "").strip()
        tournament = get_object_or_404(
            Tournament.objects.select_related("club"),
            pk=request.POST.get("id"),
        )
        if invoice_id_raw:
            try:
                postpayment_invoice = TournamentPostpaymentInvoice.objects.get(
                    pk=int(invoice_id_raw),
                    tournament=tournament,
                    user=request.user,
                )
            except (TournamentPostpaymentInvoice.DoesNotExist, ValueError):
                messages.error(request, "Ссылка на постоплату недействительна.")
                return redirect("tournament_detail", slug=tournament.slug)
            if (
                postpayment_invoice.status
                != TournamentPostpaymentInvoice.Status.PENDING
            ):
                messages.error(request, "Инвойс постоплаты недоступен для оплаты.")
                return redirect("tournament_detail", slug=tournament.slug)
        unavailable_reason = _tournament_payment_unavailable_reason(
            tournament, cast(User, request.user), postpayment_invoice
        )
        if unavailable_reason:
            messages.info(request, unavailable_reason)
            return redirect("tournament_detail", slug=tournament.slug)
        tournament_member = _get_tournament_club_member(request.user, tournament)
        if (
            tournament.club_id
            and not (
                getattr(request.user, "is_staff", False)
                or getattr(request.user, "is_superuser", False)
            )
            and tournament_member is None
        ):
            messages.error(
                request,
                "Оплата клубного турнира доступна только активным участникам клуба.",
            )
            return redirect("tournament_detail", slug=tournament.slug)

        amount_decimal = (
            postpayment_invoice.amount
            if postpayment_invoice is not None
            else _get_discounted_tournament_entry_fee(request, tournament)
        )
        tournament_total_amount = amount_decimal
        balance_to_apply = Decimal("0.00")
        if tournament_member is not None:
            from apps.clubs.finance_services import (
                calculate_balance_payment_breakdown,
                reserve_member_balance,
                spend_member_balance,
            )
            from apps.clubs.models import ClubMemberBalanceTransaction

            breakdown = calculate_balance_payment_breakdown(
                tournament_member,
                amount_decimal,
            )
            balance_to_apply = breakdown.balance_to_apply
            if breakdown.balance_to_apply > 0 and breakdown.external_amount_due > 0:
                try:
                    balance_transaction = reserve_member_balance(
                        tournament_member,
                        breakdown.balance_to_apply,
                        source=ClubMemberBalanceTransaction.Source.TOURNAMENT_PAYMENT,
                        description=f"Оплата турнира «{tournament.name}»",
                        reference=f"tournament:{tournament.id}",
                        metadata={"tournament_id": tournament.id},
                    )
                except ValueError:
                    messages.error(
                        request,
                        "Не удалось зарезервировать средства с баланса. Обновите страницу и попробуйте снова.",
                    )
                    return _build_preview_redirect(request, payment_type)

            if breakdown.external_amount_due <= 0:
                balance_transaction = spend_member_balance(
                    tournament_member,
                    breakdown.balance_to_apply,
                    source=ClubMemberBalanceTransaction.Source.TOURNAMENT_PAYMENT,
                    description=f"Оплата турнира «{tournament.name}»",
                    reference=f"tournament:{tournament.id}",
                    metadata={"tournament_id": tournament.id},
                )

                # We do not need yookassa, the entire amount was covered by balance.
                record_metadata = {
                    "payment_type": "tournament",
                    "item_id": str(tournament.id),
                    "next": request.POST.get("next", "").strip(),
                    "club_id": str(tournament.club_id) if tournament.club_id else "",
                    "club_slug": tournament.club.slug if tournament.club_id else "",
                    "balance_amount": f"{breakdown.balance_to_apply:.2f}",
                    "total_amount": f"{amount_decimal:.2f}",
                    "balance_transaction_id": (
                        str(balance_transaction.id) if balance_transaction else ""
                    ),
                }
                if postpayment_invoice is not None:
                    record_metadata["postpayment_invoice_id"] = str(
                        postpayment_invoice.pk
                    )

                pr = PaymentRecord.objects.create(
                    user=request.user,
                    payment_type="tournament",
                    item_id=str(tournament.id),
                    amount=amount_decimal,
                    status="succeeded",
                    yookassa_payment_id="balance_"
                    + (str(balance_transaction.id) if balance_transaction else "free"),
                    metadata=record_metadata,
                )

                finalize_successful_payment(pr, request)

                success_url = reverse("payment_success")
                success_url += "?" + urlencode(
                    {
                        "type": "tournament",
                        "id": tournament.id,
                        "next": request.POST.get("next", "").strip(),
                        "amount": f"{amount_decimal:.2f}",
                    }
                )
                return redirect(success_url)

            amount_decimal = breakdown.external_amount_due
        if tournament.club_id and amount_decimal > 0:
            from apps.clubs.payment_utils import decrypt_secret
            from apps.clubs.views.helpers import _get_club_payment_settings

            club_payment_settings = _get_club_payment_settings(tournament.club)
            if club_payment_settings is None:
                if balance_transaction is not None:
                    from apps.clubs.finance_services import cancel_reserved_balance

                    cancel_reserved_balance(balance_transaction)
                messages.error(
                    request,
                    "Клуб ещё не подключил свою YooKassa. Онлайн-оплата турнира временно недоступна.",
                )
                return _build_preview_redirect(request, payment_type)
            try:
                club_payment_secret = decrypt_secret(
                    club_payment_settings.payment_api_key
                )
            except Exception as exc:
                if balance_transaction is not None:
                    from apps.clubs.finance_services import cancel_reserved_balance

                    cancel_reserved_balance(balance_transaction)
                logger.warning(
                    "Не удалось расшифровать ключ YooKassa клуба для оплаты турнира: %s",
                    exc,
                )
                messages.error(request, "Ошибка платёжных настроек клуба.")
                return _build_preview_redirect(request, payment_type)

    if amount_decimal <= 0:
        messages.error(request, "Укажите корректную сумму оплаты.")
        return _build_preview_redirect(request, payment_type)

    amount_str = f"{amount_decimal:.2f}"
    item_id = request.POST.get("id", "").strip()
    next_url = request.POST.get("next", "").strip()

    # Для подписки пользователь может включить автопродление и сохранение карты.
    enable_autopay = False
    if payment_type in ("subscription", "club_plan") and request.user.is_authenticated:
        raw_autopay = str(request.POST.get("enable_autopay", "")).strip().lower()
        enable_autopay = raw_autopay in {"1", "true", "on", "yes"}

    if payment_type == "donation":
        description = "Поддержка проекта TennisFan (донат)"
    elif payment_type == "subscription":
        description = "Подписка TennisFan"
        if item_id:
            try:
                tier = SubscriptionTier.objects.filter(pk=int(item_id)).first()
                if tier:
                    description = f"Подписка TennisFan: {tier.get_name_display()}"
            except (ValueError, TypeError):
                pass
    elif payment_type == "club_plan":
        description = "Оплата клубного тарифа TennisFan"
        if item_id:
            try:
                from apps.clubs.models import ClubPlayerPlan

                plan = (
                    ClubPlayerPlan.objects.select_related("club")
                    .filter(pk=int(item_id))
                    .first()
                )
                if plan:
                    description = f"Клубный тариф {plan.club.name}: {plan.name}"
            except (ValueError, TypeError):
                pass
    elif payment_type == "tournament":
        if tournament is not None and tournament.club_id:
            description = f"Вступительный взнос за турнир клуба {tournament.club.name}: {tournament.name}"
        else:
            description = "Взнос за участие в турнире TennisFan"
    else:
        description = "Оплата на TennisFan"

    return_url_absolute = request.build_absolute_uri(reverse("payment_return"))
    metadata = {
        "payment_type": payment_type,
        "item_id": item_id or "",
        "next": next_url or "",
    }
    if postpayment_invoice is not None:
        metadata["postpayment_invoice_id"] = str(postpayment_invoice.id)
    if request.user.is_authenticated:
        metadata["user_id"] = str(request.user.pk)
    if tournament is not None and tournament.club_id:
        metadata["club_id"] = str(tournament.club_id)
        metadata["club_slug"] = tournament.club.slug
    if payment_type in ("subscription", "club_plan") and enable_autopay:
        # Маркер в metadata — в логах и ЛК ЮKassa будет видно, что платёж
        # используется для включения автопродления подписки.
        metadata["enable_autopay"] = "1"

    # Email для чека 54-ФЗ (обязателен при включённой передаче чеков в ЛК ЮKassa)
    receipt_email = ""
    if request.user.is_authenticated and getattr(request.user, "email", None):
        receipt_email = (request.user.email or "").strip()
    if not receipt_email or "@" not in receipt_email:
        name_or_email = (request.POST.get("name_or_email") or "").strip()
        if "@" in name_or_email:
            receipt_email = name_or_email
    if not receipt_email or "@" not in receipt_email:
        receipt_email = (
            getattr(settings, "DEFAULT_FROM_EMAIL", "") or "tennis@tennisfan.ru"
        )

    try:
        if tournament is not None and tournament.club_id:
            if club_payment_settings is None:
                raise RuntimeError("Отсутствуют платёжные реквизиты клуба.")
            payment_id, confirmation_url = create_payment_with_credentials(
                shop_id=club_payment_settings.payment_shop_id,
                secret_key=club_payment_secret,
                amount=amount_str,
                return_url=return_url_absolute,
                description=description[:128],
                metadata=metadata,
                customer_email=receipt_email,
            )
        else:
            shop_id = (getattr(settings, "YOOKASSA_SHOP_ID", None) or "").strip()
            secret_key = (getattr(settings, "YOOKASSA_SECRET_KEY", None) or "").strip()
            if not shop_id or not secret_key:
                logger.warning(
                    "YooKassa: ключи не заданы. SHOP_ID=%s, SECRET_KEY=%s. "
                    "В Environment не должно быть комментариев (#) и пустых строк; задайте переменные отдельными строками.",
                    "пусто" if not shop_id else "задан",
                    "пусто" if not secret_key else "задан",
                )
                messages.error(
                    request,
                    "Платёжный шлюз временно недоступен. Попробуйте позже или свяжитесь с нами.",
                )
                return _build_preview_redirect(request, payment_type)
            payment_id, confirmation_url = create_payment(
                amount=amount_str,
                return_url=return_url_absolute,
                description=description[:128],
                metadata=metadata,
                customer_email=receipt_email,
                save_payment_method=(
                    enable_autopay
                    if payment_type in ("subscription", "club_plan")
                    else None
                ),
            )
    except (ValueError, RuntimeError) as e:
        if balance_transaction is not None:
            from apps.clubs.finance_services import cancel_reserved_balance

            cancel_reserved_balance(balance_transaction)
        logger.exception("YooKassa create_payment failed: %s", e)
        messages.error(
            request,
            "Не удалось создать платёж. Проверьте сумму и попробуйте снова.",
        )
        return _build_preview_redirect(request, payment_type)
    except Exception as e:
        if balance_transaction is not None:
            from apps.clubs.finance_services import cancel_reserved_balance

            cancel_reserved_balance(balance_transaction)
        logger.exception("YooKassa create_payment unexpected error: %s", e)
        messages.error(
            request,
            "Не удалось создать платёж. Средства с баланса возвращены — попробуйте снова.",
        )
        return _build_preview_redirect(request, payment_type)

    payment_user = (
        request.user
        if request.user.is_authenticated
        else _get_or_create_donation_guest_user()
    )

    _log_offer_acceptance(
        request,
        user=payment_user,
        payment_type=payment_type,
        item_id=item_id,
        payment_id=payment_id,
    )

    # Store metadata on PaymentRecord so we can finalize correctly from a webhook
    record_metadata = {
        "payment_type": payment_type,
        "item_id": item_id,
        "next": next_url,
        "enable_autopay": "1" if enable_autopay else "",
    }
    if payment_type == "donation":
        record_metadata["name_or_email"] = request.POST.get("name_or_email", "").strip()
        record_metadata["comment"] = request.POST.get("comment", "").strip()
    if tournament is not None:
        record_metadata["balance_amount"] = f"{balance_to_apply:.2f}"
        record_metadata["total_amount"] = f"{tournament_total_amount:.2f}"
        if tournament.club_id:
            record_metadata["club_id"] = str(tournament.club_id)
            record_metadata["club_slug"] = tournament.club.slug
        if postpayment_invoice is not None:
            record_metadata["postpayment_invoice_id"] = str(postpayment_invoice.id)
    if balance_transaction is not None:
        record_metadata["balance_transaction_id"] = str(balance_transaction.id)

    if is_first_offer:
        record_metadata[FIRST_OFFER_KEY] = "1"

    # CREATE PENDING RECORD
    _create_payment_record(
        user=payment_user,
        payment_type=payment_type,
        item_id=item_id,
        amount_str=amount_str,
        payment_id=payment_id,
        autopay_enabled=enable_autopay,
        status="pending",
        metadata=record_metadata,
    )

    pending_data = {
        "payment_id": payment_id,
        "payment_type": payment_type,
        "item_id": item_id,
        "next": next_url,
        "enable_autopay": (
            "1"
            if payment_type in ("subscription", "club_plan") and enable_autopay
            else ""
        ),
    }
    if payment_type == "donation":
        pending_data["amount"] = amount_str
        pending_data["name_or_email"] = request.POST.get("name_or_email", "").strip()
        pending_data["comment"] = request.POST.get("comment", "").strip()
    else:
        # Подписка и турнир: сохраняем фактическую сумму (региональная цена, акция 1 ₽ и т.д.)
        pending_data["amount"] = amount_str
    if payment_type == "tournament" and tournament is not None:
        pending_data["balance_amount"] = f"{balance_to_apply:.2f}"
        pending_data["total_amount"] = f"{tournament_total_amount:.2f}"
        if tournament.club_id:
            pending_data["club_id"] = str(tournament.club_id)
            pending_data["club_slug"] = tournament.club.slug
        if postpayment_invoice is not None:
            pending_data["postpayment_invoice_id"] = str(postpayment_invoice.id)
    if balance_transaction is not None:
        pending_data["balance_transaction_id"] = str(balance_transaction.id)
    request.session["yookassa_pending"] = pending_data
    request.session.modified = True
    return redirect(confirmation_url)


_TOURNAMENT_ENTRY_FINALIZED_AT = "_tournament_entry_finalized_at"


def _notify_successful_tournament_payment(
    tournament: Tournament,
    user: User,
    *,
    amount: str,
    is_postpayment: bool,
) -> None:
    """Отправить подтверждения уже сохранённого платежа, не откатывая его из-за уведомлений."""
    try:
        from apps.core.telegram_notify import notify_tournament_entry_payment

        notify_tournament_entry_payment(tournament, user, amount=amount)
    except Exception:
        payment_log.exception("Ошибка уведомления об оплате турнира {}", tournament.pk)
    try:
        from apps.core.email_service import send_tournament_entry_receipt_email

        send_tournament_entry_receipt_email(
            user, tournament, amount=amount, is_postpayment=is_postpayment
        )
    except Exception:
        payment_log.exception("Ошибка отправки квитанции турнира {}", tournament.pk)


def _progress_tournament_after_payment(tournament_id: int) -> None:
    """Проверить запуск после фиксации оплаты; ошибка сетки не отменяет получение денег."""
    tournament = Tournament.objects.filter(pk=tournament_id).first()
    if (
        tournament is None
        or tournament.postpayment_window_started_at is None
        or tournament.bracket_generated
        or tournament.status in ("cancelled", "completed")
        or get_pending_postpayment_invoices(tournament).exists()
    ):
        return
    try:
        finalize_postpayment_window(tournament)
    except Exception:
        payment_log.exception(
            "Не удалось запустить турнир {} после оплаты", tournament_id
        )


@transaction.atomic
def _finalize_successful_tournament_payment(payment_record: PaymentRecord) -> None:
    """Сохранить любой полученный взнос один раз, не открывая закрытую регистрацию."""
    from apps.tournaments.models import (
        TournamentEntryPayment,
        TournamentEntryRefundRequest,
    )

    record = PaymentRecord.objects.select_for_update().get(pk=payment_record.pk)
    metadata = dict(record.metadata or {})
    if record.status != "succeeded" or metadata.get(_TOURNAMENT_ENTRY_FINALIZED_AT):
        return
    try:
        tournament_id = int(record.item_id)
    except (TypeError, ValueError):
        payment_log.warning("У платежа {} некорректный ID турнира", record.pk)
        return
    tournament = Tournament.objects.select_for_update().filter(pk=tournament_id).first()
    if tournament is None:
        payment_log.warning("Турнир платежа {} не найден", record.pk)
        return
    _confirm_tournament_balance_payment(record, tournament)
    user = cast(User, record.user)
    already_registered = user_is_registered(tournament, user)
    had_received_onsite = tournament.onsite_payments.filter(
        user=user, status="received"
    ).exists()
    TournamentEntryPayment.objects.get_or_create(tournament=tournament, user=user)
    close_expected_onsite_payments(tournament, user=user, reason="online_payment")
    invoice_id_raw = metadata.get("postpayment_invoice_id")
    invoice = None
    if invoice_id_raw:
        try:
            invoice_id = int(invoice_id_raw)
        except (TypeError, ValueError):
            invoice_id = None
        if invoice_id is not None:
            invoice = (
                TournamentPostpaymentInvoice.objects.select_for_update()
                .filter(pk=invoice_id, tournament=tournament, user=user)
                .first()
            )
        if (
            invoice is not None
            and invoice.status != TournamentPostpaymentInvoice.Status.PAID
        ):
            invoice.status = TournamentPostpaymentInvoice.Status.PAID
            if invoice.paid_at is None:
                invoice.paid_at = timezone.now()
            invoice.save(update_fields=["status", "paid_at"])
    cancel_pending_entry_invoice(tournament, user)
    # Отмена сохраняет участников для возобновления, но не отменяет возврат
    # пришедшего позже взноса. Открытое окно постоплаты действующего участника
    # при этом не считается причиной для возврата.
    closed_reason = (
        get_registration_closed_reason(tournament)
        if not already_registered or tournament.status in ("cancelled", "completed")
        else None
    )
    player = getattr(user, "player", None)
    if (
        not already_registered
        and player is not None
        and not tournament.is_doubles()
        and closed_reason is None
    ):
        tournament.participants.add(player)
    if closed_reason or had_received_onsite:
        amount = record.amount
        try:
            total_amount = Decimal(str(metadata.get("total_amount", record.amount)))
        except (ArithmeticError, ValueError):
            total_amount = record.amount
        if total_amount.is_finite() and total_amount >= record.amount:
            amount = total_amount
        refund = TournamentEntryRefundRequest.objects.create(
            tournament=tournament,
            user=user,
            amount=amount,
            refund_ref="REF-" + secrets.token_hex(8).upper(),
        )
        metadata["tournament_entry_refund_ref"] = refund.refund_ref
        payment_log.warning(
            "Платёж {} получен без новой регистрации; создана заявка {} на ручной возврат",
            record.pk,
            refund.pk,
        )
    metadata[_TOURNAMENT_ENTRY_FINALIZED_AT] = timezone.now().isoformat()
    record.metadata = metadata
    record.save(update_fields=["metadata"])
    transaction.on_commit(
        lambda: _notify_successful_tournament_payment(
            tournament,
            user,
            amount=str(record.amount),
            is_postpayment=invoice is not None,
        )
    )
    transaction.on_commit(lambda: _progress_tournament_after_payment(tournament.pk))


def _notify_donation_received(record: PaymentRecord) -> None:
    """Поблагодарить за донат и сообщить о нём администраторам."""
    metadata = record.metadata or {}
    amount = str(record.amount)
    try:
        from apps.core.email_service import send_donation_thanks_email

        send_donation_thanks_email(record.user, amount)
    except Exception:
        payment_log.exception("Ошибка письма о донате {}", record.pk)
    try:
        from apps.core.telegram_notify import notify_donation

        notify_donation(
            amount=amount,
            name_or_email=metadata.get("name_or_email", ""),
            comment=metadata.get("comment", ""),
        )
    except Exception:
        payment_log.exception("Ошибка Telegram о донате {}", record.pk)


def _notify_subscription_paid(
    record: PaymentRecord, subscription: UserSubscription
) -> None:
    """Сообщить о выданной подписке, не отменяя её из-за сбоя уведомлений."""
    amount = str(record.amount)
    try:
        from apps.core.telegram_notify import notify_subscription_purchase

        notify_subscription_purchase(record.user, subscription.tier, amount_paid=amount)
    except Exception:
        payment_log.exception("Ошибка Telegram о подписке, платёж {}", record.pk)
    try:
        from apps.subscriptions.utils import send_subscription_purchase_email

        send_subscription_purchase_email(
            user=record.user, subscription=subscription, amount_paid=amount
        )
    except Exception:
        payment_log.exception("Ошибка письма о подписке, платёж {}", record.pk)


def _grant_club_plan(record: PaymentRecord) -> ClubPlayerPlan | None:
    """Выдать клубный тариф действующему участнику клуба."""
    from apps.clubs.models import ClubMember, ClubMemberStatus, ClubPlayerPlan
    from apps.clubs.plan_services import purchase_member_plan

    if not record.item_id.isdecimal():
        return None
    plan = (
        ClubPlayerPlan.objects.select_related("club")
        .filter(pk=int(record.item_id))
        .first()
    )
    if plan is None:
        return None
    member = (
        ClubMember.objects.select_related("club")
        .filter(club=plan.club, user=record.user, status=ClubMemberStatus.ACTIVE)
        .first()
    )
    if member is not None:
        try:
            purchase_member_plan(
                member,
                plan,
                assigned_by=cast(User, record.user),
                change_reason="Оплата клубного тарифа",
                auto_renew=(record.metadata or {}).get("enable_autopay") == "1",
            )
        except Exception:
            logger.exception("purchase_member_plan failed")
    return cast("ClubPlayerPlan", plan)


def _notify_club_plan_paid(record: PaymentRecord, plan: ClubPlayerPlan) -> None:
    """Отправить квитанцию за клубный тариф."""
    try:
        from apps.core.email_service import send_club_plan_receipt_email

        send_club_plan_receipt_email(
            record.user,
            club_name=plan.club.name,
            plan_name=plan.name,
            amount=str(record.amount),
            auto_renew=(record.metadata or {}).get("enable_autopay") == "1",
        )
    except Exception:
        payment_log.exception("Ошибка квитанции клуба, платёж {}", record.pk)


def _grant_paid_service(record: PaymentRecord) -> Callable[[], None] | None:
    """Выдать услугу и вернуть уведомление, которое отправляют после фиксации."""
    if record.payment_type == "donation":
        return partial(_notify_donation_received, record)
    if record.payment_type == "subscription":
        subscription = activate_paid_subscription(record)
        if subscription is not None:
            return partial(_notify_subscription_paid, record, subscription)
    elif record.payment_type == "club_plan":
        plan = _grant_club_plan(record)
        if plan is not None:
            return partial(_notify_club_plan_paid, record, plan)
    return None


def finalize_successful_payment(
    payment_record: PaymentRecord, request: HttpRequest | None = None
) -> None:
    """Выдать услуги после подтверждения платежа; турнирный взнос фиксировать идемпотентно."""
    if payment_record.payment_type == "tournament":
        _finalize_successful_tournament_payment(payment_record)
        return
    if payment_record.status != "succeeded":
        return
    with transaction.atomic():
        notify = _grant_paid_service(payment_record)
    _finish_paid_service(payment_record, notify)


def _finish_paid_service(
    record: PaymentRecord, notify: Callable[[], None] | None
) -> None:
    """Отправить уведомления и сохранить карту после фиксации выдачи."""
    if notify is not None:
        notify()
    if not (record.metadata or {}).get(REFUND_REQUIRED_KEY):
        _save_autopay_method(record)


def _confirm_paid_record(payment_record: PaymentRecord) -> None:
    """Перевести платёж в оплаченные и выдать услугу ровно один раз.

    Вебхук и возврат на сайт приходят одновременно. Блокировка строки пропускает
    к выдаче только первый запрос, а при сбое платёж остаётся ожидающим, и
    повторный вебхук завершает выдачу.

    Args:
        payment_record (PaymentRecord): Платёж, успех которого подтвердил шлюз.
    """
    if payment_record.payment_type == "tournament":
        PaymentRecord.objects.filter(pk=payment_record.pk).update(status="succeeded")
        payment_record.status = "succeeded"
        finalize_successful_payment(payment_record)
        return
    with transaction.atomic():
        record = PaymentRecord.objects.select_for_update().get(pk=payment_record.pk)
        if record.status == "succeeded":
            return
        record.status = "succeeded"
        record.save(update_fields=["status"])
        notify = _grant_paid_service(record)
    _finish_paid_service(record, notify)


def _save_autopay_method(payment_record: PaymentRecord) -> None:
    """Сохранить карту для автопродления, если покупатель его включил."""
    metadata = payment_record.metadata or {}
    payment_type = payment_record.payment_type
    user = payment_record.user
    if metadata.get("enable_autopay") == "1" and payment_record.yookassa_payment_id:
        try:
            from apps.payments.yookassa_client import (
                get_payment_details,
                get_payment_details_with_credentials,
            )

            details = None
            if metadata.get("club_id"):
                from apps.clubs.models import Club
                from apps.clubs.payment_utils import decrypt_secret
                from apps.clubs.views.helpers import _get_club_payment_settings

                club = Club.objects.filter(pk=metadata["club_id"]).first()
                if club:
                    club_settings = _get_club_payment_settings(club)
                    if club_settings:
                        secret = decrypt_secret(club_settings.payment_api_key)
                        details = get_payment_details_with_credentials(
                            payment_record.yookassa_payment_id,
                            club_settings.payment_shop_id,
                            secret,
                        )
            else:
                details = get_payment_details(payment_record.yookassa_payment_id)

            if details:
                payment_method = details.get("payment_method")
                if payment_method and payment_method.get("saved"):
                    pm_id = payment_method.get("id")
                    card = payment_method.get("card", {})
                    if pm_id:
                        SavedPaymentMethod.objects.update_or_create(
                            user=user,
                            payment_method_id=pm_id,
                            defaults={
                                "club_id": metadata.get("club_id") or None,
                                "card_last4": str(card.get("last4", "")),
                                "card_exp_month": str(card.get("expiry_month", "")),
                                "card_exp_year": str(card.get("expiry_year", "")),
                                "card_network": str(card.get("card_type", "")),
                                "is_active": True,
                                "is_default_for_subscriptions": payment_type
                                == "subscription",
                                "is_default_for_club_plans": payment_type
                                == "club_plan",
                                "is_default_for_club_fees": False,
                            },
                        )
        except Exception as e:
            logger.exception("Failed to save payment method: %s", e)


@csrf_exempt
def yookassa_webhook(request: HttpRequest) -> HttpResponse:
    """Фоновый вебхук от ЮKassa для подтверждения успешных платежей."""
    if request.method != "POST":
        return HttpResponse(status=405)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return HttpResponse(status=400)

    event = data.get("event")
    if event != "payment.succeeded":
        return HttpResponse(status=200)

    payment_obj = data.get("object", {})
    payment_id = payment_obj.get("id")
    if not payment_id or not isinstance(payment_id, str):
        return HttpResponse(status=200)

    try:
        pr = PaymentRecord.objects.get(yookassa_payment_id=payment_id)
    except PaymentRecord.DoesNotExist:
        return HttpResponse(status=200)

    if pr.status == "succeeded":
        if pr.payment_type == "tournament" and not pr.metadata.get(
            _TOURNAMENT_ENTRY_FINALIZED_AT
        ):
            finalize_successful_payment(pr)
        return HttpResponse(status=200)

    # Server-side verification
    status = None
    if pr.metadata.get("club_id"):
        from apps.clubs.models import Club
        from apps.clubs.payment_utils import decrypt_secret
        from apps.clubs.views.helpers import _get_club_payment_settings
        from apps.payments.yookassa_client import get_payment_status_with_credentials

        club = Club.objects.filter(pk=pr.metadata["club_id"]).first()
        if club:
            club_settings = _get_club_payment_settings(club)
            if club_settings:
                try:
                    secret = decrypt_secret(club_settings.payment_api_key)
                    status = get_payment_status_with_credentials(
                        payment_id, club_settings.payment_shop_id, secret
                    )
                except Exception:
                    pass
    else:
        from apps.payments.yookassa_client import get_payment_status

        status = get_payment_status(payment_id)

    if status == "succeeded":
        _confirm_paid_record(pr)

    return HttpResponse(status=200)


def payment_return(request: HttpRequest) -> HttpResponse:
    """Обработка возврата пользователя с формы ЮKassa.
    Теперь также является резервным методом проверки статуса, если вебхук задерживается.
    """
    pending = request.session.get("yookassa_pending")
    if not pending or not isinstance(pending, dict):
        messages.info(request, "Сессия оплаты истекла или не найдена.")
        return redirect("home")

    payment_id = pending.get("payment_id")
    payment_type = pending.get("payment_type")
    item_id = pending.get("item_id")
    next_url = pending.get("next", "").strip()
    needs_refund = False

    if payment_id:
        try:
            pr = PaymentRecord.objects.get(yookassa_payment_id=payment_id)
            if pr.status == "pending":
                # Check status
                status = None
                if pr.metadata.get("club_id"):
                    from apps.clubs.models import Club
                    from apps.clubs.payment_utils import decrypt_secret
                    from apps.clubs.views.helpers import _get_club_payment_settings
                    from apps.payments.yookassa_client import (
                        get_payment_status_with_credentials,
                    )

                    club = Club.objects.filter(pk=pr.metadata["club_id"]).first()
                    if club:
                        club_settings = _get_club_payment_settings(club)
                        if club_settings:
                            try:
                                secret = decrypt_secret(club_settings.payment_api_key)
                                status = get_payment_status_with_credentials(
                                    payment_id, club_settings.payment_shop_id, secret
                                )
                            except Exception:
                                pass
                else:
                    from apps.payments.yookassa_client import get_payment_status

                    status = get_payment_status(payment_id)

                if status == "succeeded":
                    _confirm_paid_record(pr)
            elif pr.status == "succeeded" and pr.payment_type == "tournament":
                finalize_successful_payment(pr, request)
            pr.refresh_from_db()
            needs_refund = bool((pr.metadata or {}).get(REFUND_REQUIRED_KEY))
        except PaymentRecord.DoesNotExist:
            pass

    del request.session["yookassa_pending"]
    request.session.modified = True

    if needs_refund:
        messages.warning(
            request,
            "Акция «первая подписка за 1 ₽» уже использована, поэтому второй "
            "платёж не продлил подписку. Напишите в поддержку, чтобы вернуть 1 ₽.",
        )
        return redirect("pricing")

    if payment_type == "donation" and not request.user.is_authenticated:
        messages.success(request, "Спасибо за поддержку проекта!")
        return redirect("home")

    from urllib.parse import urlencode

    from django.urls import reverse

    success_url = reverse("payment_success")
    params = []
    if payment_type:
        params.append(("type", payment_type))
    if item_id:
        params.append(("id", item_id))
    if next_url:
        params.append(("next", next_url))

    if params:
        success_url += "?" + urlencode(params)
    return redirect(success_url)


def payment_success(request: HttpRequest) -> HttpResponse:
    """Финальная страница успешного платежа. (Визуальный экран/редирект)
    Бизнес-логика выдачи теперь работает через вебхук и payment_return.
    """
    if not request.user.is_authenticated:
        from django.conf import settings
        from django.contrib import messages
        from django.shortcuts import redirect
        from django.urls import reverse

        messages.info(request, "Для просмотра необходимо войти.")
        login_url = getattr(settings, "LOGIN_URL", "login")
        return redirect(f"{reverse(login_url)}?next={request.get_full_path()}")

    from django.contrib import messages
    from django.shortcuts import redirect

    payment_type = request.GET.get("type")
    item_id = request.GET.get("id")
    next_url = request.GET.get("next", "").strip()

    if payment_type == "donation":
        messages.success(request, "Спасибо за поддержку проекта!")
        return redirect("home")

    if payment_type == "subscription":
        messages.success(request, "Оплата прошла успешно! Ваша подписка активирована.")
        player = getattr(request.user, "player", None)
        if player:
            return redirect("profile", pk=player.pk)
        return redirect("pricing")

    if payment_type == "club_plan":
        messages.success(request, "Клубный тариф успешно оформлен.")
        return redirect("clubs:my_plan")

    if payment_type == "tournament":
        messages.success(request, "Оплата вступительного взноса прошла успешно.")
        if next_url:
            return redirect(next_url)
        # Attempt to redirect to tournament if item_id is given
        if item_id:
            try:
                from apps.tournaments.models import Tournament

                tournament = Tournament.objects.filter(pk=int(item_id)).first()
                if tournament:
                    return redirect("tournament_detail", slug=tournament.slug)
            except (ValueError, TypeError):
                pass
        return redirect("tournament_list")

    if next_url:
        return redirect(next_url)
    return redirect("tournament_list")


@login_required
@require_POST
def disable_subscription_autopay(request: HttpRequest) -> HttpResponse:
    """Отключить автопродление подписки и отвязать сохранённую карту.

    Функция не влияет на текущий оплаченный период подписки: доступ к сервису
    сохраняется до окончания ``end_date``. Мы помечаем сохранённые способы
    оплаты как неактивные и удаляем флаг использования для автопродления.

    Args:
        request (HttpRequest): Текущий HTTP-запрос.

    Returns:
        HttpResponse: Редирект на страницу профиля пользователя.
    """
    methods_qs = SavedPaymentMethod.objects.filter(
        user=request.user,
        club__isnull=True,
        is_active=True,
        is_default_for_subscriptions=True,
    )
    if not methods_qs.exists():
        messages.info(
            request,
            "У вас нет активных сохранённых способов оплаты для автопродления.",
        )
    else:
        for method in methods_qs:
            method.deactivate_for_subscriptions()
        messages.success(
            request,
            "Автопродление подписки отключено, карта отвязана от автоплатежей.",
        )

    player = getattr(request.user, "player", None)
    if player:
        return redirect("profile", pk=player.pk)
    return redirect("pricing")
