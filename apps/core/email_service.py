"""
Сервис отправки email-уведомлений.

Модуль содержит функции для отправки писем пользователям: приветственное письмо
при регистрации, уведомления и др.
"""

from __future__ import annotations

import logging
import secrets
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.mail import get_connection
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

from apps.notifications.infrastructure.email import EventEmail as EmailMultiAlternatives

if TYPE_CHECKING:
    from django.http import HttpRequest

    from apps.courts.models import CourtApplication
    from apps.sparring.models import SparringRequest, SparringResponse
    from apps.tournaments.models import Match, Tournament
    from apps.training.models import CoachApplication, TrainingEnrollment
    from apps.users.models import User

logger = logging.getLogger(__name__)


def _get_site_base_url() -> str:
    """Получить базовый URL сайта для ссылок в письмах.

    Args:
        None: Функция не принимает аргументов.

    Returns:
        str: Базовый URL сайта (например, ``https://tennisfan.ru``).
    """
    base_url = getattr(settings, "TELEGRAM_BOT_SITE_BASE_URL", "").strip()
    if not base_url:
        domain = getattr(settings, "SITE_DOMAIN", "tennisfan.ru")
        base_url = f"https://{domain}"
    return base_url.rstrip("/")


def _resolve_user_email(user: User) -> str:
    """Вернуть валидный email пользователя в нормализованном виде.

    Args:
        user (User): Пользователь, для которого определяем адрес.

    Returns:
        str: Email-адрес или пустая строка, если email невалиден.
    """
    email = (getattr(user, "email", "") or "").strip().lower()
    if not email or "@" not in email:
        return ""
    return email


def _send_html_email(
    *,
    event_key: str = "platform.user_message",
    subject: str,
    template_name: str,
    context: dict[str, Any],
    recipient: str,
    category: str = "",
    timeout_seconds: float | None = None,
    notification_url: str = "",
    raise_on_failure: bool = False,
    capture_event: bool = True,
    text_template_name: str | None = None,
) -> bool:
    """Отправить HTML-письмо с текстовой fallback-версией.

    Args:
        event_key: Явный код события из реестра центра.
        subject (str): Тема письма.
        template_name (str): Путь к HTML-шаблону.
        context (dict[str, Any]): Контекст шаблона.
        recipient (str): Email получателя.
        category (str): Раздел письма для журнала ``OutboundEmail``.
        timeout_seconds: Ограничение ожидания почтового транспорта для фоновых задач.
        notification_url: Относительный адрес раздела с подробностями для ЛК и push.
        raise_on_failure: Передать ошибку SMTP worker для честного uncertain.
        capture_event: Создавать ли ЛК/push; отключается для уже записанного события.
        text_template_name: Отдельный текстовый шаблон, сохраняющий адреса ссылок.

    Returns:
        bool: ``True`` при успешной отправке, иначе ``False``.
    """
    if not recipient or "@" not in recipient:
        return False
    try:
        html_content = render_to_string(template_name, context)
        text_content = (
            render_to_string(text_template_name, context).strip()
            if text_template_name
            else strip_tags(html_content)
        )
    except Exception as exc:
        logger.exception("_send_html_email: template rendering failed: %s", exc)
        return False
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@tennisfan.ru")
    try:
        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_content,
            from_email=from_email,
            to=[recipient],
            event_key=event_key,
            notification_url=notification_url,
            capture_event=capture_event,
        )
        if timeout_seconds is not None:
            msg.connection = get_connection(timeout=timeout_seconds)
        msg.attach_alternative(html_content, "text/html")
        if category:
            msg.outbound_category = category
        return bool(msg.send(fail_silently=False))
    except Exception as exc:
        if raise_on_failure:
            raise
        logger.exception("_send_html_email: send failed to %s: %s", recipient, exc)
        return False


def send_welcome_email(user: User) -> bool:
    """Отправить приветственное письмо новому пользователю после регистрации.

    Args:
        user (User): Объект пользователя, которому отправляется письмо.

    Returns:
        bool: ``True``, если письмо отправлено успешно, ``False`` в противном случае.
    """
    email = (getattr(user, "email", "") or "").strip()
    if not email or "@" not in email:
        logger.warning("send_welcome_email: user %s has no valid email", user.pk)
        return False

    base_url = _get_site_base_url()

    player = getattr(user, "player", None)
    profile_url = ""
    if player:
        try:
            profile_url = base_url + reverse("profile", kwargs={"pk": player.pk})
        except Exception:
            profile_url = base_url + "/profile/"

    context = {
        "user": user,
        "user_name": user.get_full_name() or user.email.split("@")[0],
        "base_url": base_url,
        "profile_url": profile_url,
        "pricing_url": base_url + reverse("pricing"),
        "tournaments_url": base_url + reverse("tournament_list"),
        "telegram_bot_url": getattr(settings, "TELEGRAM_PUBLIC_COMMUNITY_URL", "")
        or "https://t.me/TennisFanu",
        "support_email": getattr(settings, "DEFAULT_FROM_EMAIL", "tennis@tennisfan.ru"),
    }

    subject = "Добро пожаловать в TennisFan!"

    try:
        html_content = render_to_string("emails/welcome.html", context)
        text_content = strip_tags(html_content)
    except Exception as exc:
        logger.exception("send_welcome_email: template rendering failed: %s", exc)
        return False

    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@tennisfan.ru")

    try:
        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_content,
            from_email=from_email,
            to=[email],
            event_key="account.welcome",
        )
        msg.attach_alternative(html_content, "text/html")
        msg.outbound_category = "registration"
        msg.send(fail_silently=False)
        logger.info("send_welcome_email: sent to %s (user %s)", email, user.pk)
        return True
    except Exception as exc:
        logger.exception("send_welcome_email: failed to send to %s: %s", email, exc)
        return False


def send_subscription_pre_debit_notification(
    user: User,
    *,
    amount_rub: str,
    tier_name: str,
    end_date_str: str,
    profile_url: str,
) -> bool:
    """Уведомление за 24ч до автосписания (требование ФЗ 376-ФЗ).

    Args:
        user: Пользователь.
        amount_rub: Сумма списания в рублях.
        tier_name: Название тарифа.
        end_date_str: Дата окончания подписки.
        profile_url: Ссылка на профиль для отключения автосписания.

    Returns:
        True, если письмо отправлено успешно.
    """
    email = (getattr(user, "email", "") or "").strip()
    if not email or "@" not in email:
        logger.warning(
            "send_subscription_pre_debit_notification: user %s has no valid email",
            user.pk,
        )
        return False
    subject = "TennisFan: завтра автосписание подписки"

    body = (
        f"Здравствуйте!\n\n"
        f"Ваша подписка «{tier_name}» истекает {end_date_str}.\n\n"
        f"Завтра с привязанной карты будет автоматически списано {amount_rub} ₽ "
        f"для продления подписки.\n\n"
        f"Чтобы отключить автосписание и отвязать карту, перейдите в профиль:\n"
        f"{profile_url}\n\n"
        f"С уважением,\nКоманда TennisFan"
    )

    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@tennisfan.ru")

    try:
        msg = EmailMultiAlternatives(
            subject=subject,
            body=body,
            from_email=from_email,
            to=[email],
            event_key="subscription.pre_debit",
        )
        msg.outbound_category = "subscription"
        msg.send(fail_silently=False)
        logger.info(
            "send_subscription_pre_debit_notification: sent to %s (user %s)",
            email,
            user.pk,
        )
        return True
    except Exception as exc:
        logger.exception(
            "send_subscription_pre_debit_notification: failed to send to %s: %s",
            email,
            exc,
        )
        return False


def send_tournament_cancelled_email(
    user: User,
    tournament: Tournament,
    refunded_ft: int,
    reason: str,
) -> bool:
    """Отправить письмо игроку об отмене турнира и возврате FT.

    Args:
        user (User): Получатель письма.
        tournament (Tournament): Отменённый турнир.
        refunded_ft (int): Количество возвращённых FT.
        reason (str): Причина отмены.

    Returns:
        bool: ``True``, если письмо успешно отправлено.
    """
    email = _resolve_user_email(user)
    if not email:
        return False
    base_url = _get_site_base_url()
    return _send_html_email(
        subject=f"TennisFan: турнир «{tournament.name}» отменён",
        template_name="emails/tournament_cancelled.html",
        context={
            "user": user,
            "tournament": tournament,
            "refunded_ft": refunded_ft,
            "reason": reason,
            "tournament_url": f"{base_url}{reverse('tournament_detail', args=[tournament.slug])}",
            "base_url": base_url,
        },
        recipient=email,
        category="tournament",
        event_key="tournament.cancelled",
    )


def send_tournament_participant_withdrawn_email(
    user: User,
    tournament: Tournament,
    *,
    match_lines: list[str],
    refunded_ft: int,
    has_entry_refund: bool,
) -> bool:
    """Отправить письмо снятому участнику о закрытии матчей «Без игры».

    Args:
        user (User): Снятый участник.
        tournament (Tournament): Турнир.
        match_lines (list[str]): Строки с описанием закрытых матчей.
        refunded_ft (int): Сколько FT возвращено (0 если не возвращали).
        has_entry_refund (bool): Есть ли заявка на возврат денежного взноса.

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    email = _resolve_user_email(user)
    if not email:
        return False
    base_url = _get_site_base_url()
    return _send_html_email(
        subject=f"TennisFan: вы сняты с турнира «{tournament.name}»",
        template_name="emails/tournament_participant_withdrawn.html",
        context={
            "user": user,
            "tournament": tournament,
            "match_lines": match_lines,
            "refunded_ft": refunded_ft,
            "has_entry_refund": has_entry_refund,
            "tournament_url": f"{base_url}{reverse('tournament_detail', args=[tournament.slug])}",
            "base_url": base_url,
        },
        recipient=email,
        category="tournament",
        event_key="tournament.withdrawn",
    )


def send_tournament_opponent_match_closed_email(
    user: User,
    tournament: Tournament,
    *,
    withdrawn_label: str,
    match_line: str,
    match_url: str,
) -> bool:
    """Отправить письмо сопернику о закрытии матча из-за снятия участника.

    Args:
        user (User): Соперник снятого участника.
        tournament (Tournament): Турнир.
        withdrawn_label (str): Имя снятого игрока/команды.
        match_line (str): Описание матча.
        match_url (str): Абсолютная ссылка на матч.

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    email = _resolve_user_email(user)
    if not email:
        return False
    base_url = _get_site_base_url()
    return _send_html_email(
        subject=f"TennisFan: матч в турнире «{tournament.name}» закрыт без игры",
        template_name="emails/tournament_opponent_match_closed.html",
        context={
            "user": user,
            "tournament": tournament,
            "withdrawn_label": withdrawn_label,
            "match_line": match_line,
            "match_url": match_url,
            "tournament_url": f"{base_url}{reverse('tournament_detail', args=[tournament.slug])}",
            "base_url": base_url,
        },
        recipient=email,
        category="tournament",
        event_key="match.opponent_withdrawn",
    )


def send_match_deadline_changed_email(
    user: User,
    tournament: Tournament,
    *,
    new_deadline_str: str,
    old_deadline_str: str = "",
    round_name: str = "",
    match_url: str = "",
) -> bool:
    """Отправить письмо участнику об изменении дедлайна матча.

    Args:
        user (User): Получатель письма.
        tournament (Tournament): Турнир матча.
        new_deadline_str (str): Новый дедлайн (строка для отображения).
        old_deadline_str (str): Предыдущий дедлайн (строка), если был.
        round_name (str): Название тура.
        match_url (str): Абсолютная ссылка на матч.

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    email = _resolve_user_email(user)
    if not email:
        return False
    base_url = _get_site_base_url()
    return _send_html_email(
        subject=f"TennisFan: изменён дедлайн матча в «{tournament.name}»",
        template_name="emails/match_deadline_changed.html",
        context={
            "user": user,
            "tournament": tournament,
            "new_deadline_str": new_deadline_str,
            "old_deadline_str": old_deadline_str,
            "round_name": round_name,
            "match_url": match_url,
            "tournament_url": f"{base_url}{reverse('tournament_detail', args=[tournament.slug])}",
            "base_url": base_url,
        },
        recipient=email,
        category="tournament",
        event_key="match.deadline_changed",
    )


def send_match_deadline_reminder_email(
    user: User,
    match: Match,
    *,
    days_left: int,
    match_url: str = "",
) -> bool:
    """Напомнить участнику о дедлайне матча и возможном штрафе за неявку.

    Работает и для турнирных матчей, и для спаррингов без турнира.

    Args:
        user: Получатель.
        match: Матч с приближающимся дедлайном.
        days_left: Осталось дней до дедлайна (1 или 2).
        match_url: Абсолютная ссылка на матч.

    Returns:
        True, если письмо отправлено.
    """
    from apps.tournaments.sparring_deadlines import can_extend_sparring_deadline

    email = _resolve_user_email(user)
    if not email:
        return False
    tournament = match.tournament
    base_url = _get_site_base_url()
    deadline_str = ""
    if match.deadline:
        deadline_str = timezone.localtime(match.deadline).strftime("%d.%m.%Y %H:%M")
    days_label = "1 день" if days_left == 1 else f"{days_left} дня"
    match_path = reverse("match_detail", args=[match.pk])
    subject_suffix = f" — «{tournament.name}»" if tournament else " (спарринг)"
    return _send_html_email(
        subject=f"TennisFan: до дедлайна матча {days_label}{subject_suffix}",
        template_name="emails/match_deadline_reminder.html",
        context={
            "user": user,
            "tournament": tournament,
            "match": match,
            "days_left": days_left,
            "can_extend_deadline": can_extend_sparring_deadline(
                match, getattr(user, "player", None)
            ),
            "days_label": days_label,
            "deadline_str": deadline_str,
            "player1": match.get_player1_display(),
            "player2": match.get_player2_display(),
            "round_name": match.round_name,
            "match_url": match_url or f"{base_url}{match_path}",
            "tournament_url": (
                f"{base_url}{reverse('tournament_detail', args=[tournament.slug])}"
                if tournament
                else ""
            ),
            "base_url": base_url,
        },
        recipient=email,
        category="tournament",
        event_key="match.deadline_reminder",
    )


def send_match_deadline_overdue_admin_email(
    user: User,
    match: Match,
    *,
    manage_url: str = "",
) -> bool:
    """Отправить администратору письмо о просроченном дедлайне матча.

    Args:
        user: Получатель (сотрудник платформы или админ клуба).
        match: Просроченный матч.
        manage_url: Относительная ссылка на управление турниром.

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    email = _resolve_user_email(user)
    if not email:
        return False
    tournament = match.tournament
    if tournament is None:
        return False
    base_url = _get_site_base_url()
    deadline_str = ""
    if match.deadline:
        deadline_str = timezone.localtime(match.deadline).strftime("%d.%m.%Y")
    match_path = reverse("match_detail", args=[match.pk])
    manage_path = manage_url or reverse("tournament_manage", args=[tournament.slug])
    return _send_html_email(
        subject=f"TennisFan: просрочен дедлайн матча в «{tournament.name}»",
        template_name="emails/match_deadline_overdue_admin.html",
        context={
            "user": user,
            "tournament": tournament,
            "match": match,
            "player1": match.get_player1_display(),
            "player2": match.get_player2_display(),
            "round_name": match.round_name,
            "deadline_str": deadline_str,
            "match_url": f"{base_url}{match_path}",
            "manage_url": f"{base_url}{manage_path}",
            "base_url": base_url,
        },
        recipient=email,
        category="tournament",
        event_key="match.overdue_admin",
    )


def send_tournament_postpayment_opened_email(
    user: User,
    tournament: Tournament,
    *,
    amount: str,
    due_at: str,
    payment_url: str,
    onsite_url: str = "",
) -> bool:
    """Отправить письмо об открытии окна постоплаты со ссылкой на оплату.

    Args:
        user (User): Получатель.
        tournament (Tournament): Турнир.
        amount (str): Сумма взноса.
        due_at (str): Срок оплаты (локальное время, строка).
        payment_url (str): Абсолютная ссылка на оплату.
        onsite_url (str): Ссылка на подтверждение оплаты на корте (если разрешена).

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    email = _resolve_user_email(user)
    if not email:
        return False
    return _send_html_email(
        subject=f"TennisFan: оплатите участие в турнире «{tournament.name}»",
        template_name="emails/tournament_postpayment_opened.html",
        context={
            "user": user,
            "tournament": tournament,
            "amount": amount,
            "due_at": due_at,
            "payment_url": payment_url,
            "onsite_url": onsite_url,
            "base_url": _get_site_base_url(),
        },
        recipient=email,
        category="tournament",
        event_key="tournament.payment_opened",
    )


def send_tournament_postpayment_1h_reminder_email(
    user: User,
    tournament: Tournament,
    *,
    due_at: str,
    payment_url: str,
    onsite_url: str = "",
) -> bool:
    """Отправить письмо-напоминание за 1 час до конца постоплаты.

    Args:
        user (User): Получатель.
        tournament (Tournament): Турнир.
        due_at (str): Срок оплаты (локальное время, строка).
        payment_url (str): Абсолютная ссылка на оплату.
        onsite_url (str): Ссылка на подтверждение оплаты на корте (если разрешена).

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    email = _resolve_user_email(user)
    if not email:
        return False
    return _send_html_email(
        subject=f"TennisFan: остался 1 час на оплату «{tournament.name}»",
        template_name="emails/tournament_postpayment_1h_reminder.html",
        context={
            "user": user,
            "tournament": tournament,
            "due_at": due_at,
            "payment_url": payment_url,
            "onsite_url": onsite_url,
            "base_url": _get_site_base_url(),
        },
        recipient=email,
        category="tournament",
        event_key="tournament.payment_reminder",
    )


def send_tournament_postpayment_resend_email(
    user: User,
    tournament: Tournament,
    *,
    amount: str,
    due_at: str,
    payment_url: str,
    onsite_url: str = "",
) -> bool:
    """Повторно отправить письмо со ссылкой на оплату постоплаты.

    Args:
        user (User): Получатель.
        tournament (Tournament): Турнир.
        amount (str): Сумма взноса.
        due_at (str): Срок оплаты (локальное время, строка).
        payment_url (str): Абсолютная ссылка на оплату.
        onsite_url (str): Ссылка на подтверждение оплаты на корте (если разрешена).

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    email = _resolve_user_email(user)
    if not email:
        return False
    return _send_html_email(
        subject=f"TennisFan: напоминание об оплате «{tournament.name}»",
        template_name="emails/tournament_postpayment_reminder.html",
        context={
            "user": user,
            "tournament": tournament,
            "amount": amount,
            "due_at": due_at,
            "payment_url": payment_url,
            "onsite_url": onsite_url,
            "base_url": _get_site_base_url(),
        },
        recipient=email,
        category="tournament",
        event_key="tournament.payment_link",
    )


def send_tournament_entry_fancoin_confirmed_email(
    user: User,
    tournament: Tournament,
    *,
    fancoin_spent: int,
    fancoin_balance: int,
    had_payment_request: bool,
) -> bool:
    """Отправить письмо о подтверждении участия за счёт FT.

    Args:
        user (User): Получатель письма.
        tournament (Tournament): Турнир.
        fancoin_spent (int): Количество списанных FT.
        fancoin_balance (int): Остаток FT после списания.
        had_payment_request (bool): Был ли ранее запрос оплаты в рублях.

    Returns:
        bool: ``True``, если письмо отправлено успешно.
    """
    email = _resolve_user_email(user)
    if not email:
        return False
    base_url = _get_site_base_url()
    if had_payment_request:
        intro_text = (
            "Ранее мы просили оплатить вступительный взнос в рублях, "
            "но на вашем балансе достаточно FT — участие подтверждено автоматически."
        )
    else:
        intro_text = (
            "Ваше участие в турнире подтверждено: вступительный взнос "
            "покрыт с баланса подписки."
        )
    return _send_html_email(
        subject=f"TennisFan: участие в турнире «{tournament.name}» подтверждено",
        template_name="emails/tournament_entry_fancoin_confirmed.html",
        context={
            "user": user,
            "tournament": tournament,
            "fancoin_spent": fancoin_spent,
            "fancoin_balance": fancoin_balance,
            "intro_text": intro_text,
            "confirmed_at": timezone.now(),
            "tournament_url": f"{base_url}{reverse('tournament_detail', args=[tournament.slug])}",
            "base_url": base_url,
        },
        recipient=email,
        category="tournament",
        event_key="tournament.fancoin_paid",
    )


def send_tournament_entry_receipt_email(
    user: User,
    tournament: Tournament,
    amount: str | None,
    is_postpayment: bool,
) -> bool:
    """Отправить чек-подтверждение об оплате турнирного взноса.

    Args:
        user (User): Получатель письма.
        tournament (Tournament): Турнир, за который внесён взнос.
        amount (str | None): Сумма платежа в строковом виде.
        is_postpayment (bool): Флаг постоплаты после открытия окна доплат.

    Returns:
        bool: ``True``, если письмо отправлено успешно.
    """
    email = _resolve_user_email(user)
    if not email:
        return False
    base_url = _get_site_base_url()
    return _send_html_email(
        subject=f"TennisFan: оплата турнирного взноса «{tournament.name}»",
        template_name="emails/tournament_entry_receipt.html",
        context={
            "user": user,
            "tournament": tournament,
            "amount": amount or "не указана",
            "is_postpayment": is_postpayment,
            "paid_at": timezone.now(),
            "tournament_url": f"{base_url}{reverse('tournament_detail', args=[tournament.slug])}",
        },
        recipient=email,
        category="tournament",
        event_key="tournament.receipt",
    )


def send_club_plan_receipt_email(
    user: User,
    *,
    club_name: str,
    plan_name: str,
    amount: str | None,
    auto_renew: bool,
) -> bool:
    """Отправить подтверждение оплаты клубного тарифа.

    Args:
        user (User): Получатель письма.
        club_name (str): Название клуба.
        plan_name (str): Название тарифа клуба.
        amount (str | None): Сумма оплаты.
        auto_renew (bool): Включено ли автопродление.

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    email = _resolve_user_email(user)
    if not email:
        return False
    base_url = _get_site_base_url()
    return _send_html_email(
        subject=f"TennisFan: оплата клубного тарифа «{plan_name}»",
        template_name="emails/club_plan_receipt.html",
        context={
            "user": user,
            "club_name": club_name,
            "plan_name": plan_name,
            "amount": amount or "не указана",
            "auto_renew": auto_renew,
            "paid_at": timezone.now(),
            "profile_url": (
                f"{base_url}{reverse('profile', kwargs={'pk': user.player.pk})}"
                if hasattr(user, "player")
                else base_url
            ),
        },
        recipient=email,
        category="subscription",
        event_key="club.plan_receipt",
    )


def send_coach_application_decision_email(
    application: CoachApplication,
    *,
    approved: bool,
) -> bool:
    """Отправить письмо о результате рассмотрения заявки тренера.

    Args:
        application (CoachApplication): Заявка тренера.
        approved (bool): Итог рассмотрения заявки.

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    recipient = (
        application.applicant_email or ""
    ).strip().lower() or _resolve_user_email(application.applicant_user)
    if not recipient:
        return False
    return _send_html_email(
        subject="TennisFan: решение по заявке тренера",
        template_name="emails/coach_application_decision.html",
        context={
            "application": application,
            "approved": approved,
        },
        recipient=recipient,
        category="other",
        event_key="training.coach_decision",
    )


def send_training_enrollment_email(enrollment: TrainingEnrollment) -> bool:
    """Уведомить администраторов до распределения, затем только назначенного тренера.

    Args:
        enrollment (TrainingEnrollment): Созданная заявка игрока.

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    from apps.notifications.services import capture_email_event
    from apps.training.enrollment_services import enrollment_admins
    from apps.training.models import TrainingEnrollment as Enrollment

    if enrollment.pk:
        enrollment = Enrollment.objects.select_related(
            "training",
            "assigned_coach__user",
            "player__user",
            "desired_court",
        ).get(pk=enrollment.pk)

    training = enrollment.training
    awaiting_distribution = enrollment.assigned_at is None
    coach = enrollment.assigned_coach
    users = (
        enrollment_admins()
        if awaiting_distribution
        else ([coach.user] if coach is not None and coach.user is not None else [])
    )

    base_url = _get_site_base_url()
    created_at = enrollment.created_at
    if created_at is not None:
        created_at = timezone.localtime(created_at)

    desired_court = ""
    court = enrollment.desired_court
    if court is not None:
        city = (court.city or "").strip()
        name = (court.name or "").strip()
        desired_court = " — ".join(part for part in (city, name) if part)

    enrollment_path = (
        reverse("admin:training_trainingenrollment_change", args=[enrollment.pk])
        if awaiting_distribution
        else reverse("enrollment_detail", kwargs={"pk": enrollment.pk})
    )
    details = [
        f"{enrollment.get_display_name()} оставил(а) заявку на тренировку «{training.title}».",
        f"Исходный тренер: {enrollment.requested_coach_name or 'Не указан'}.",
        (
            "Ожидает распределения администратором."
            if awaiting_distribution
            else f"Заявка назначена тренеру: {coach.name if coach else 'Не указан'}."
        ),
        f"Населённый пункт: {training.city}.",
    ]
    for label, value in (
        ("Telegram", enrollment.telegram),
        ("WhatsApp / телефон", enrollment.whatsapp),
        ("Email", enrollment.email),
        ("Желаемый корт", desired_court),
        ("Предпочтительное время", str(enrollment.preferred_datetime or "")),
        ("Пожелания", enrollment.message),
    ):
        if value:
            details.append(f"{label}: {value}")
    sent = False
    for user in users:
        if not user.is_active:
            continue
        # ЛК и push независимы от наличия email и результата SMTP.
        capture_email_event(
            "training.enrollment", user, url=enrollment_path, message="\n".join(details)
        )
        recipient = _resolve_user_email(user)
        if not recipient:
            continue
        sent = (
            _send_html_email(
                subject=f"TennisFan: заявка на тренировку «{training.title}»",
                template_name="emails/training_enrollment.html",
                context={
                    "coach_name": user.get_display_name(),
                    "awaiting_distribution": awaiting_distribution,
                    "training": training,
                    "enrollment": enrollment,
                    "full_name": enrollment.get_display_name(),
                    "telegram": (enrollment.telegram or "").strip(),
                    "whatsapp": (enrollment.whatsapp or "").strip(),
                    "email": (enrollment.email or "").strip(),
                    "desired_court": desired_court,
                    "message": (enrollment.message or "").strip(),
                    "created_at": created_at,
                    "enrollment_url": f"{base_url}{enrollment_path}",
                    "training_url": (
                        f"{base_url}{reverse('training_detail', kwargs={'slug': training.slug})}"
                    ),
                },
                recipient=recipient,
                category="other",
                event_key="training.enrollment",
                notification_url=enrollment_path,
                capture_event=False,
            )
            or sent
        )
    return sent


def send_court_application_decision_email(
    application: CourtApplication,
    *,
    approved: bool,
) -> bool:
    """Отправить письмо о результате рассмотрения заявки на корт.

    Args:
        application (CourtApplication): Заявка на корт.
        approved (bool): Признак одобрения заявки.

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    recipient = (application.applicant_email or "").strip().lower()
    if not recipient or "@" not in recipient:
        return False
    return _send_html_email(
        subject="TennisFan: решение по заявке на добавление корта",
        template_name="emails/court_application_decision.html",
        context={
            "application": application,
            "approved": approved,
        },
        recipient=recipient,
        category="other",
        event_key="court.application_decision",
    )


def send_donation_thanks_email(user: User, amount: str | None) -> bool:
    """Отправить письмо-благодарность за донат авторизованному пользователю.

    Args:
        user (User): Получатель письма.
        amount (str | None): Сумма доната.

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    email = _resolve_user_email(user)
    if not email:
        return False
    return _send_html_email(
        subject="Спасибо за поддержку TennisFan",
        template_name="emails/donation_thanks.html",
        context={
            "user": user,
            "amount": amount or "не указана",
            "paid_at": timezone.now(),
        },
        recipient=email,
        category="subscription",
        event_key="payment.donation",
    )


def send_subscription_autorenew_failed_email(
    user: User,
    tier_name: str,
    reason: str,
) -> bool:
    """Отправить уведомление о неуспешном автосписании подписки.

    Args:
        user (User): Получатель письма.
        tier_name (str): Название тарифа.
        reason (str): Причина ошибки списания.

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    email = _resolve_user_email(user)
    if not email:
        return False
    base_url = _get_site_base_url()
    profile_url = base_url
    if hasattr(user, "player"):
        profile_url = f"{base_url}{reverse('profile', kwargs={'pk': user.player.pk})}"
    return _send_html_email(
        subject="TennisFan: автопродление подписки не выполнено",
        template_name="emails/subscription_autorenew_failed.html",
        context={
            "user": user,
            "tier_name": tier_name,
            "reason": reason,
            "profile_url": profile_url,
        },
        recipient=email,
        category="subscription",
        event_key="subscription.renewal_failed",
    )


def send_password_changed_email(user: User, request: HttpRequest | None = None) -> bool:
    """Отправить security-письмо о смене пароля.

    Args:
        user (User): Пользователь, у которого изменён пароль.
        request (HttpRequest | None): HTTP-запрос для извлечения IP-адреса.

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    email = _resolve_user_email(user)
    if not email:
        return False
    ip_address = ""
    if request is not None:
        ip_address = (
            str(request.META.get("HTTP_X_FORWARDED_FOR", "")).split(",")[0].strip()
            or str(request.META.get("REMOTE_ADDR", "")).strip()
        )
    return _send_html_email(
        subject="TennisFan: пароль аккаунта изменён",
        template_name="emails/security_password_changed.html",
        context={"user": user, "event_at": timezone.now(), "ip_address": ip_address},
        recipient=email,
        category="security",
        event_key="account.password_changed",
    )


def send_phone_changed_email(user: User, old_phone: str, new_phone: str) -> bool:
    """Отправить security-письмо о смене телефона в профиле.

    Args:
        user (User): Пользователь, изменивший телефон.
        old_phone (str): Предыдущее значение телефона.
        new_phone (str): Новое значение телефона.

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    email = _resolve_user_email(user)
    if not email:
        return False
    return _send_html_email(
        subject="TennisFan: номер телефона в профиле изменён",
        template_name="emails/security_phone_changed.html",
        context={
            "user": user,
            "old_phone": old_phone or "не указан",
            "new_phone": new_phone or "не указан",
            "event_at": timezone.now(),
        },
        recipient=email,
        category="security",
        event_key="account.phone_changed",
    )


def send_login_method_changed_email(user: User, recipient: str, change: str) -> bool:
    """Предупредить владельца об изменении способа входа.

    Args:
        user (User): Пользователь, у которого изменился вход.
        recipient (str): Адрес владельца; при смене email — прежний.
        change (str): Описание изменения для письма.

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    if not recipient:
        return False
    return _send_html_email(
        subject="TennisFan: способ входа в аккаунт изменён",
        template_name="emails/security_login_method_changed.html",
        context={"user": user, "change": change, "event_at": timezone.now()},
        recipient=recipient,
        category="security",
        event_key="account.login_method_changed",
    )


def send_email_verification(user: User) -> bool:
    """Создать токен и отправить письмо подтверждения email.

    Args:
        user (User): Пользователь, которому нужно подтвердить email.

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    from apps.users.models import EmailVerificationToken

    email = _resolve_user_email(user)
    if not email:
        return False
    if getattr(user, "email_verified", False):
        return True
    token = secrets.token_urlsafe(32)
    expires_at = timezone.now() + timedelta(days=7)
    EmailVerificationToken.objects.filter(user=user, used_at__isnull=True).update(
        used_at=timezone.now()
    )
    EmailVerificationToken.objects.create(
        user=user,
        token=token,
        expires_at=expires_at,
    )
    base_url = _get_site_base_url()
    verify_url = f"{base_url}{reverse('verify_email_confirm', kwargs={'token': token})}"
    return _send_html_email(
        subject="TennisFan: подтвердите ваш email",
        template_name="emails/email_verification.html",
        context={"user": user, "verify_url": verify_url, "expires_at": expires_at},
        recipient=email,
        category="registration",
        event_key="account.email_verification",
    )


def send_new_tournament_email(
    user: User,
    tournament: Tournament,
    *,
    raise_on_failure: bool = False,
    timeout_seconds: float | None = None,
) -> bool:
    """Отправить branded-письмо о старте нового турнира.

    Args:
        user (User): Получатель письма.
        tournament (Tournament): Созданный турнир.
        raise_on_failure: Передать ошибку SMTP worker без слепого повтора.
        timeout_seconds: Ограничить время сетевой попытки из очереди.

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    email = _resolve_user_email(user)
    if not email:
        return False
    base_url = _get_site_base_url()
    tournament_url = f"{base_url}{reverse('tournament_detail', args=[tournament.slug])}"
    user_name = user.get_display_name() or user.email.split("@")[0]
    start_str = (
        tournament.start_date.strftime("%d.%m.%Y")
        if getattr(tournament, "start_date", None)
        else ""
    )
    city = getattr(tournament, "city", "") or ""
    logo_url = f"{base_url}/static/images/logo.png"
    support_email = getattr(settings, "DEFAULT_FROM_EMAIL", "tennis@tennisfan.ru")
    from apps.users.skill_levels import skill_with_ntrp

    category_codes = list(
        tournament.allowed_categories.values_list("category", flat=True)
    )
    allowed_categories = [skill_with_ntrp(code) for code in category_codes]
    return _send_html_email(
        subject=f"TennisFan: новый турнир «{tournament.name}»",
        template_name="emails/new_tournament.html",
        context={
            "user": user,
            "user_name": user_name,
            "tournament": tournament,
            "tournament_name": tournament.name,
            "tournament_url": tournament_url,
            "start_date": start_str,
            "city": city,
            "allowed_categories": allowed_categories,
            "base_url": base_url,
            "logo_url": logo_url,
            "support_email": support_email,
        },
        recipient=email,
        category="new_tournament",
        event_key="tournament.created",
        raise_on_failure=raise_on_failure,
        timeout_seconds=timeout_seconds,
    )


def send_tournament_completed_email(
    user: User,
    tournament: Tournament,
    context: dict[str, Any],
) -> bool:
    """Отправить branded-письмо с итогами завершённого турнира.

    Args:
        user: Получатель письма.
        tournament: Завершённый турнир.
        context: Контекст шаблона (тема, место, очки, кубок, подиум).

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    email = _resolve_user_email(user)
    if not email:
        return False
    subject = str(context.get("subject") or "").strip()
    if not subject:
        subject = f"TennisFan: турнир «{tournament.name}» завершён"
    return _send_html_email(
        subject=subject,
        template_name="emails/tournament_completed.html",
        context=context,
        recipient=email,
        category="tournament",
        event_key="tournament.completed",
    )


def send_city_sparring_email(
    user: User,
    *,
    player_name: str,
    city: str,
    sparring_path: str,
    kind_label: str,
) -> bool:
    """Письмо игрокам города: кто-то ищет партнёра для спарринга.

    Args:
        user: Получатель.
        player_name: Имя автора заявки.
        city: Населённый пункт заявки.
        sparring_path: Относительная ссылка на заявку.
        kind_label: Вид спарринга для текста письма.

    Returns:
        bool: ``True``, если письмо отправлено.
    """
    if not bool(getattr(settings, "USER_NOTIFICATIONS_EMAIL_ENABLED", True)):
        return False
    email = _resolve_user_email(user)
    if not email:
        return False
    base_url = _get_site_base_url()
    sparring_url = f"{base_url}{sparring_path}"
    user_name = user.get_display_name() or email.split("@")[0]
    logo_url = f"{base_url}/static/images/logo.png"
    support_email = getattr(settings, "DEFAULT_FROM_EMAIL", "tennis@tennisfan.ru")
    subject_name = player_name.strip() or "Игрок"
    if len(subject_name) > 80:
        subject_name = subject_name[:77].rstrip() + "..."
    return _send_html_email(
        subject=f"TennisFan: {subject_name} ищет партнёра для спарринга",
        template_name="emails/city_sparring.html",
        context={
            "user": user,
            "user_name": user_name,
            "player_name": player_name,
            "city": city,
            "kind_label": kind_label,
            "sparring_url": sparring_url,
            "base_url": base_url,
            "logo_url": logo_url,
            "support_email": support_email,
        },
        recipient=email,
        category="other",
        event_key="sparring.published",
    )


def send_sparring_response_email(
    user: User,
    *,
    request: SparringRequest,
    response: SparringResponse,
) -> bool:
    """Отправить автору заявки письмо с данными откликнувшегося игрока и контактами.

    Письмо уходит независимо от настроек Telegram-бота. Запись в личном кабинете
    и push уже созданы бизнес-событием, поэтому повторно их не дублируем.

    Args:
        user: Автор заявки и получатель письма.
        request: Заявка, на которую откликнулись.
        response: Отклик с выбранным способом связи.

    Returns:
        bool: ``True``, если письмо принято почтовым транспортом.
    """
    from apps.users.models import SkillLevel, User

    if not bool(getattr(settings, "USER_NOTIFICATIONS_EMAIL_ENABLED", True)):
        return False
    active_user = User.objects.filter(pk=user.pk, is_active=True).first()
    if active_user is None:
        return False
    user = active_user
    email = _resolve_user_email(user)
    if not email:
        return False
    respondent = response.respondent
    base_url = _get_site_base_url()
    my_requests_url = f"{base_url}{reverse('sparring_my_requests')}"

    schedule_parts = [
        part.strip()
        for part in (request.preferred_days, request.preferred_time)
        if part and part.strip()
    ]
    place = ", ".join(
        part for part in (request.preferred_location, request.city) if part
    )
    age_range = ""
    if request.desired_partner_age_min and request.desired_partner_age_max:
        age_range = (
            f"{request.desired_partner_age_min}–{request.desired_partner_age_max} лет"
        )
    elif request.desired_partner_age_min:
        age_range = f"от {request.desired_partner_age_min} лет"
    elif request.desired_partner_age_max:
        age_range = f"до {request.desired_partner_age_max} лет"

    request_facts = [
        ("Когда", " · ".join(schedule_parts)),
        ("Где", place),
        (
            "Уровень",
            request.desired_categories_display if request.desired_category else "",
        ),
        ("Возраст партнёра", age_range),
    ]

    return _send_html_email(
        subject=f"TennisFan: {respondent} откликнулся на вашу заявку",
        template_name="emails/sparring_response.html",
        text_template_name="emails/sparring_response.txt",
        context={
            "user": user,
            "user_name": user.get_display_name() or email.split("@")[0],
            "respondent": respondent,
            "respondent_name": str(respondent),
            "respondent_age": respondent.age,
            "respondent_skill": (
                dict(SkillLevel.choices).get(
                    respondent.skill_level, respondent.skill_level
                )
                if respondent.skill_level
                else ""
            ),
            "respondent_rating": int(respondent.total_points or 0),
            "respondent_matches": respondent.matches_played,
            "respondent_wins": respondent.matches_won,
            "contact_method": response.get_contact_method_display(),
            "confirmation_hours": request.confirmation_hours_left,
            "request": request,
            "request_description": request.description,
            "request_facts": [fact for fact in request_facts if fact[1]],
            "my_requests_url": my_requests_url,
            "respondent_profile_url": (
                f"{base_url}{reverse('profile', args=[respondent.pk])}"
            ),
            "base_url": base_url,
            "logo_url": f"{base_url}/static/images/logo.png",
            "support_email": getattr(
                settings, "DEFAULT_FROM_EMAIL", "tennis@tennisfan.ru"
            ),
        },
        recipient=email,
        category="other",
        event_key="sparring.response",
        notification_url=reverse("sparring_my_requests"),
        capture_event=False,
    )
