"""
Users views.
"""

import hashlib
import json
import logging
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, cast

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordResetForm
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from apps.core.decorators import login_required_with_message
from apps.core.models import (
    EmailDeliveryBanner,
    LegalAcceptanceLog,
    UserTelegramLink,
)
from apps.core.redirects import append_next, get_safe_next_url
from apps.core.sports import Sport
from apps.legal.utils import LEGAL_DOCUMENT_PATHS, LEGAL_VERSION_LENGTH
from apps.notifications.presentation import settings_context

from .context_processors import invalidate_unread_notifications_cache
from .forms import (
    DUPLICATE_EMAIL_MESSAGE,
    EmailAuthenticationForm,
    PlayerProfileForm,
    UserRegistrationForm,
)
from .models import (
    EmailVerificationToken,
    Notification,
    NtrpTestResult,
    Player,
    SocialIdentity,
    User,
)
from .notification_inbox import build_inbox_context
from .rating_utils import get_starting_points
from .sport_rating import (
    PADEL_LEVEL_CHOICES,
    PadelStrengthAlreadySet,
    get_sport_profile,
    padel_entry_complete,
    set_padel_strength,
)
from .verification import try_auto_verify

logger = logging.getLogger(__name__)

PASSWORD_RESET_LIMIT = 5
PASSWORD_RESET_WINDOW_SECONDS = 15 * 60
REGISTRATION_LIMIT = 30
REGISTRATION_WINDOW_SECONDS = 60 * 60


class PasswordResetRateLimitedView(auth_views.PasswordResetView):
    """Ограничивает публичные запросы восстановления по IP и адресу.

    Ответ всегда совпадает с успешным, чтобы лимит не раскрывал наличие аккаунта.
    """

    def form_valid(self, form: PasswordResetForm) -> HttpResponse:
        """Пропускает письмо только в пределах общего окна частоты.

        Args:
            form: Валидная форма с адресом восстановления.

        Returns:
            HttpResponse: Редирект на страницу «письмо отправлено».
        """
        email = str(form.cleaned_data.get("email", ""))
        if not _password_reset_allowed(self.request, email):
            logger.warning("Password reset throttled")
            return redirect(self.get_success_url())
        return super().form_valid(form)


class PasswordChangeNotifyView(auth_views.PasswordChangeView):
    """Смена пароля с отправкой security-письма."""

    def form_valid(self, form):
        """Сохранить новый пароль и отправить уведомление пользователю.

        Args:
            form: Валидная форма смены пароля.

        Returns:
            HttpResponse: Ответ базового обработчика.
        """
        response = super().form_valid(form)
        try:
            from apps.core.email_service import send_password_changed_email

            send_password_changed_email(self.request.user, self.request)
        except Exception:
            logger.exception(
                "send_password_changed_email failed | user=%s",
                getattr(self.request.user, "pk", None),
            )
        return response


class PasswordResetConfirmNotifyView(auth_views.PasswordResetConfirmView):
    """Подтверждение сброса пароля с security-уведомлением."""

    def form_valid(self, form):
        """Сохранить пароль из формы и отправить security-письмо.

        Args:
            form: Валидная форма сброса пароля.

        Returns:
            HttpResponse: Ответ базового обработчика.
        """
        with transaction.atomic():
            response = super().form_valid(form)
            # Привязку мог добавить тот, от кого владелец восстанавливает доступ.
            removed, _ = SocialIdentity.objects.filter(user=form.user).delete()
        if removed:
            messages.info(
                self.request,
                "Для безопасности мы отключили вход через соцсети. "
                "Подключите их заново в редактировании профиля.",
            )
        try:
            user = form.user
            from apps.core.email_service import send_password_changed_email

            send_password_changed_email(user, self.request)
        except Exception:
            logger.exception("send_password_changed_email failed after reset confirm")
        return response


def _get_request_ip(request) -> str | None:
    forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR", "").strip()
    if forwarded_for:
        return forwarded_for.split(",")[0].strip() or None
    remote_addr = request.META.get("REMOTE_ADDR", "").strip()
    return remote_addr or None


def _password_reset_bucket(kind: str, value: str) -> str:
    """Строит не содержащий PII ключ окна частоты.

    Args:
        kind: ``ip`` или ``email``.
        value: Значение, которое нельзя хранить в кэше открытым.

    Returns:
        Короткий хэш значения.
    """
    digest = hashlib.sha256(value.strip().lower().encode()).hexdigest()[:32]
    return f"password-reset:{kind}:{digest}"


def _password_reset_allowed(request: HttpRequest, email: str) -> bool:
    """Проверяет и увеличивает лимиты восстановления для IP и адреса.

    Args:
        request: Запрос с IP-адресом.
        email: Введённый адрес.

    Returns:
        Можно ли отправить очередное письмо.
    """
    ip = _get_request_ip(request) or "unknown"
    keys = (
        _password_reset_bucket("ip", ip),
        _password_reset_bucket("email", email),
    )
    try:
        if any(int(cache.get(key) or 0) >= PASSWORD_RESET_LIMIT for key in keys):
            return False
        for key in keys:
            if cache.add(key, 1, timeout=PASSWORD_RESET_WINDOW_SECONDS):
                continue
            try:
                cache.incr(key)
            except ValueError:
                cache.set(key, 1, timeout=PASSWORD_RESET_WINDOW_SECONDS)
        return True
    except Exception:
        # Недоступный кэш не должен блокировать восстановление доступа.
        logger.warning("Password reset rate limit unavailable", exc_info=True)
        return True


def _hash_for_log(value: str) -> str:
    """Вернуть короткий необратимый хэш значения для логов.

    Args:
        value: Email, IP или другой идентификатор.

    Returns:
        str: Первые 16 символов SHA-256.
    """
    return hashlib.sha256((value or "").strip().lower().encode()).hexdigest()[:16]


def _is_registration_submission(request: HttpRequest) -> bool:
    """Определить, что POST пришёл из формы регистрации.

    Args:
        request: HTTP-запрос.

    Returns:
        bool: True для формы регистрации.
    """
    form_type = (request.POST.get("form_type") or "").strip()
    if form_type:
        return form_type == "register"
    return "email" in request.POST and "city" in request.POST


def _registration_allowed(request: HttpRequest) -> bool:
    """Проверить и увеличить лимит попыток регистрации с одного IP.

    Args:
        request: Запрос с IP-адресом.

    Returns:
        bool: Можно ли обрабатывать очередную попытку.
    """
    ip = _get_request_ip(request) or "unknown"
    key = f"registration:{_hash_for_log(ip)}"
    try:
        if int(cache.get(key) or 0) >= REGISTRATION_LIMIT:
            return False
        if cache.add(key, 1, timeout=REGISTRATION_WINDOW_SECONDS):
            return True
        try:
            cache.incr(key)
        except ValueError:
            cache.set(key, 1, timeout=REGISTRATION_WINDOW_SECONDS)
        return True
    except Exception:
        # Недоступный кэш не должен блокировать регистрацию.
        logger.warning("auth: registration rate limit unavailable", exc_info=True)
        return True


def _send_registration_notifications(user, player) -> bool:
    """Отправить уведомления о регистрации, не ломая основной сценарий.

    Args:
        user: Созданный пользователь.
        player: Созданный профиль игрока.

    Returns:
        bool: Удалось ли отправить письмо с подтверждением email.
    """
    try:
        from apps.core.telegram_notify import notify_new_registration

        notify_new_registration(user, player)
    except Exception:
        logger.exception("auth: registration telegram notify failed | user=%s", user.pk)
    if not user.email:
        return False
    try:
        from apps.core.email_service import send_welcome_email

        send_welcome_email(user)
    except Exception:
        logger.exception("auth: registration welcome email failed | user=%s", user.pk)
    try:
        from apps.core.email_service import send_email_verification

        return bool(send_email_verification(user))
    except Exception:
        logger.exception(
            "auth: registration verification email failed | user=%s",
            user.pk,
        )
        return False


def _log_registration_rejected(
    request: HttpRequest, form: UserRegistrationForm
) -> None:
    """Записать отказ регистрации без персональных данных.

    Args:
        request: HTTP-запрос.
        form: Невалидная форма регистрации.
    """
    logger.warning(
        "auth: registration rejected | ip=%s email_hash=%s fields=%s",
        _get_request_ip(request),
        _hash_for_log(str(form.data.get("email") or "")),
        ",".join(sorted(form.errors)),
    )


def _log_registration_legal_acceptances(request: HttpRequest, user: User) -> None:
    """Сохранить независимые подтверждения регистрации и предъявленную политику."""
    ip_address = _get_request_ip(request)
    user_agent = request.META.get("HTTP_USER_AGENT", "").strip()
    for document_slug in ("personal-data", "terms", "privacy"):
        text = LEGAL_DOCUMENT_PATHS[document_slug].read_text(encoding="utf-8")
        digest = hashlib.sha256(text.encode()).hexdigest()
        LegalAcceptanceLog.objects.create(
            user=user,
            document_slug=document_slug,
            document_version=digest[:LEGAL_VERSION_LENGTH],
            source="registration",
            ip_address=ip_address,
            user_agent=user_agent,
            metadata={
                "document_text": text,
                "document_sha256": digest,
                "subject": {"id": user.pk},
                "personal_data_checked": True,
                "terms_checked": True,
                "event": (
                    "notice_presented" if document_slug == "privacy" else "acceptance"
                ),
            },
        )


def _can_view_profile_stats(request_user: Any, player: Player) -> bool:
    """Проверить доступ владельца профиля к статистике и графикам."""
    if request_user != player.user:
        return True

    subscription = getattr(player.user, "subscription", None)
    if subscription is None or not subscription.is_valid():
        return False

    tier = getattr(subscription, "tier", None)
    return bool(tier is not None and tier.can_see_stats)


def _map_ntrp_to_skill_level(level: Decimal) -> str:
    """Категория силы по десятым, чтобы 2.44 оставался в диапазоне «до 2.4»."""
    from .rating_utils import map_ntrp_to_skill_level, ntrp_category_band

    return map_ntrp_to_skill_level(ntrp_category_band(level))


def _get_profile_progress_data(
    player: Player, *, platform_only: bool = False, sport: str = "tennis"
) -> list[dict[str, Any]]:
    """
    Build time series for profile charts: from registration to today,
    cumulative points, matches count, win rate %.
    Returns list with match-by-match data including rating changes.
    Each match entry: {"date": "YYYY-MM-DD", "points": int, "matches": int, "win_rate": float,
                       "won": bool, "fan_delta": float, "ntrp_before": float, "ntrp_after": float}.
    """
    from apps.core.sports import sport_code
    from apps.tournaments.models import Match, TournamentPlayerResult
    from apps.users.rating_utils import rating_to_ntrp_level
    from apps.users.sport_rating import sport_chart_totals

    sport = sport_code(sport)
    totals = sport_chart_totals(player, sport)

    # Events: (date, rating_after, matches_delta, wins_delta, won, fan_delta, ntrp_before, ntrp_after, match_id, opponent, score, event_dt)
    events: list[tuple[Any, ...]] = []

    # Completed matches (singles: player1/player2; doubles: team1/team2)
    from apps.tournaments.retroactive import exclude_draft_retroactive_matches

    match_qs = (
        exclude_draft_retroactive_matches(
            Match.objects.filter(
                Q(player1=player)
                | Q(player2=player)
                | Q(team1__player1=player)
                | Q(team1__player2=player)
                | Q(team2__player1=player)
                | Q(team2__player2=player)
            )
        )
        .filter(status__in=[Match.MatchStatus.COMPLETED, Match.MatchStatus.WALKOVER])
        .distinct()
        .select_related(
            "tournament",
            "winner",
            "winner_team",
            "player1",
            "player2",
            "team1",
            "team2",
        )
        .order_by("completed_datetime", "scheduled_datetime", "pk")
    )
    if platform_only:
        match_qs = match_qs.filter(tournament__club__isnull=True)
    match_qs = match_qs.filter(sport=sport)

    # Текущий рейтинг выбранного вида спорта для расчета изменений
    current_rating = float(totals["points"])

    # Проходим матчи в обратном порядке, чтобы вычислить рейтинг до каждого матча
    matches_list = list(match_qs)
    matches_list.reverse()

    for m in matches_list:
        event_date = (
            (m.completed_datetime and m.completed_datetime.date())
            or (m.scheduled_datetime and m.scheduled_datetime.date())
            or timezone.now().date()
        )
        # Points for this player in this match (non-FAN/round_robin store in match)
        if m.team1_id and m.team2_id:
            on_team1 = m.team1 and (
                m.team1.player1_id == player.pk or m.team1.player2_id == player.pk
            )
            fan_delta = m.rating_delta_player1 if on_team1 else m.rating_delta_player2
        else:
            fan_delta = (
                m.rating_delta_player1
                if m.player1_id == player.pk
                else m.rating_delta_player2
            )

        won = bool(
            (m.winner_id == player.pk)
            or (
                m.winner_team_id
                and m.team1_id
                and m.winner_team_id == m.team1_id
                and (m.team1.player1_id == player.pk or m.team1.player2_id == player.pk)
            )
            or (
                m.winner_team_id
                and m.team2_id
                and m.winner_team_id == m.team2_id
                and (m.team2.player1_id == player.pk or m.team2.player2_id == player.pk)
            )
        )

        # Вычисляем рейтинг до матча (вычитаем дельту из текущего)
        rating_after = current_rating
        rating_before = current_rating - (fan_delta or 0.0)

        # Вычисляем уровень силы до и после матча
        ntrp_before_val = rating_to_ntrp_level(rating_before)
        ntrp_after_val = rating_to_ntrp_level(rating_after)
        ntrp_before = float(ntrp_before_val) if ntrp_before_val else 0.0
        ntrp_after = float(ntrp_after_val) if ntrp_after_val else 0.0

        # Обновляем текущий рейтинг для следующей итерации
        current_rating = rating_before

        # Соперник и счёт для tooltip
        on_team1 = (
            m.team1_id
            and (m.team1.player1_id == player.pk or m.team1.player2_id == player.pk)
        ) or (m.player1_id == player.pk)
        opponent = m.get_player2_display() if on_team1 else m.get_player1_display()
        event_dt = m.completed_datetime or m.scheduled_datetime or timezone.now()
        # Для графика FAN используем фактический рейтинг после матча (points_player1/2 часто 0)
        events.append(
            (
                event_date,
                rating_after,
                1,
                1 if won else 0,
                won,
                fan_delta or 0.0,
                ntrp_before,
                ntrp_after,
                m.pk,
                opponent,
                m.score_display,
                event_dt,
            )
        )

    # Переворачиваем обратно для правильного порядка (от старых к новым)
    events.reverse()

    # FAN tournament results (points awarded at tournament end) - добавляем в конец
    fan_results = (
        TournamentPlayerResult.objects.filter(player=player)
        .select_related("tournament")
        .order_by("tournament__end_date", "tournament__pk")
    )
    if platform_only:
        fan_results = fan_results.filter(tournament__club__isnull=True)
    fan_results = fan_results.filter(tournament__sport=sport)
    for r in fan_results:
        event_date = (
            r.tournament.end_date or r.tournament.start_date or timezone.now().date()
        )
        event_dt = timezone.now()
        if r.tournament.end_date:
            from datetime import datetime

            event_dt = timezone.make_aware(
                datetime.combine(r.tournament.end_date, datetime.min.time())
            )
        elif r.tournament.start_date:
            from datetime import datetime

            event_dt = timezone.make_aware(
                datetime.combine(r.tournament.start_date, datetime.min.time())
            )
        events.append(
            (
                event_date,
                r.fan_points,
                0,
                0,
                None,
                0.0,
                0.0,
                0.0,
                None,
                "",
                "",
                event_dt,
            )
        )

    # Сортировка: по дате, затем по времени (сохраняем хронологический порядок матчей в один день)
    events.sort(key=lambda x: (x[0], x[11] if len(x) > 11 else timezone.now()))

    # Cumulative series from registration (match_id, opponent, score для матчей)
    start = player.created_at.date() if player.created_at else timezone.now().date()
    result = [
        {
            "date": start.isoformat(),
            "points": 0.0,
            "matches": 0,
            "win_rate": 0.0,
            "won": None,
            "fan_delta": 0.0,
            "ntrp_before": 0.0,
            "ntrp_after": 0.0,
        }
    ]
    cum_pts = 0.0
    cum_matches = 0
    cum_wins = 0

    for ev in events:
        event_date, d_pts, d_m, d_w, won, fan_delta, ntrp_before, ntrp_after = ev[:8]
        match_id = ev[8] if len(ev) > 8 else None
        opponent = ev[9] if len(ev) > 9 else ""
        score = ev[10] if len(ev) > 10 else ""
        cum_matches += d_m
        cum_wins += d_w
        wr = round(cum_wins / cum_matches * 100, 1) if cum_matches else 0.0
        # Для матчей: points = фактический рейтинг (total_points) после матча
        # Для турнирных очков: cum_pts не меняем (это сезонные очки, не FAN-рейтинг)
        if d_m > 0:
            cum_pts = float(d_pts)  # d_pts = rating_after, храним точное значение
        entry = {
            "date": event_date.isoformat(),
            "points": cum_pts,
            "matches": cum_matches,
            "win_rate": wr,
            "won": won if d_m > 0 else None,  # Только для матчей
            "fan_delta": fan_delta if d_m > 0 else 0.0,
            "ntrp_before": ntrp_before if d_m > 0 else 0.0,
            "ntrp_after": ntrp_after if d_m > 0 else 0.0,
        }
        if d_m > 0 and match_id:
            entry["match_id"] = match_id
            entry["match_opponent"] = opponent
            entry["match_score"] = score
        result.append(entry)

    today = timezone.now().date()
    if (
        result
        and result[-1]["date"] != today.isoformat()
        and (cum_matches > 0 or cum_pts != 0)
    ):
        result.append(
            {
                "date": today.isoformat(),
                "points": float(totals["points"]),
                "matches": int(totals["matches"]),
                "win_rate": float(totals["win_rate"]),
                "won": None,
                "fan_delta": 0.0,
                "ntrp_before": 0.0,
                "ntrp_after": float(totals["ntrp"]),
            }
        )

    # Последняя точка совпадает с итогами выбранного вида спорта
    if result:
        last_pts = result[-1]["points"]
        last_matches = result[-1]["matches"]
        sport_points = float(totals["points"])
        sport_matches = int(totals["matches"])
        if last_pts > 0 and last_pts != sport_points:
            ratio_pts = sport_points / last_pts
            for r in result:
                r["points"] = round(float(r["points"]) * ratio_pts, 1)
        else:
            result[-1]["points"] = sport_points
        if last_matches > 0 and last_matches != sport_matches:
            ratio_m = sport_matches / last_matches
            for r in result:
                r["matches"] = int(round(r["matches"] * ratio_m))
        else:
            result[-1]["matches"] = sport_matches
        result[-1]["win_rate"] = float(totals["win_rate"])
        if result[-1].get("ntrp_after") == 0.0:
            result[-1]["ntrp_after"] = float(totals["ntrp"])

    return result


def create_registration_profile(
    request: HttpRequest, user: User, form: UserRegistrationForm
) -> Player:
    """Создать профиль, стартовый рейтинг и согласия для любого способа регистрации."""
    level_decimal = form.cleaned_data["ntrp_level"]
    if not isinstance(level_decimal, Decimal):
        level_decimal = Decimal(str(level_decimal))
    skill = _map_ntrp_to_skill_level(level_decimal)
    starting_pts = get_starting_points(level_decimal)
    player = Player.objects.create(
        user=user,
        birth_date=form.cleaned_data.get("birth_date"),
        gender=form.cleaned_data.get("gender") or "",
        country=form.cleaned_data.get("country") or "RU",
        city=form.cleaned_data["city"].strip(),
        ntrp_level=level_decimal,
        skill_level=skill,
        total_points=starting_pts,
        hidden_rating=float(starting_pts),
        is_verified=False,  # В рейтинг попадает после модерации или загрузки аватара
    )

    quiz_raw = form.cleaned_data.get("ntrp_quiz_payload") or ""
    if quiz_raw:
        try:
            quiz_data = json.loads(quiz_raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            quiz_data = None
        if isinstance(quiz_data, dict):
            NtrpTestResult.objects.create(
                player=player,
                source=NtrpTestResult.Source.REGISTRATION,
                total_score=quiz_data.get("total_score") or None,
                level=level_decimal,
                starting_points=float(starting_pts),
                applied_to_rating=True,
                answers=quiz_data.get("answers") or [],
            )

    _log_registration_legal_acceptances(request, user)
    return cast(Player, player)


@never_cache
def auth(request):
    """Объединённая страница регистрации и входа с анимацией переключения.
    never_cache предотвращает кэширование страницы (и устаревание CSRF-токена) — иначе на мобильных возможна 403 CSRF.
    """
    # Определяем активный режим из GET параметра или по умолчанию register
    active_mode = request.GET.get("mode", "register")
    if active_mode not in ("register", "login"):
        active_mode = "register"

    # Адрес возврата: рекламный трафик приходит с конкретного турнира,
    # и после входа или регистрации человек должен вернуться именно туда.
    next_url = get_safe_next_url(request)

    register_form = None
    login_form = None
    # По умолчанию при загрузке показываем шаг 1 регистрации.
    show_register_step2 = False

    if request.method == "POST":
        if _is_registration_submission(request):
            # Форма регистрации
            active_mode = "register"
            register_form = UserRegistrationForm(request.POST)
            if not _registration_allowed(request):
                logger.warning(
                    "auth: registration throttled | ip=%s", _get_request_ip(request)
                )
                register_form.is_valid()
                register_form.add_error(
                    None,
                    "Слишком много попыток регистрации. Подождите несколько минут "
                    "и попробуйте снова.",
                )
            elif register_form.is_valid():
                try:
                    with transaction.atomic():
                        user = register_form.save()
                        player = create_registration_profile(
                            request, user, register_form
                        )
                except IntegrityError:
                    # Гонка двух одновременных отправок: пользователь уже создан.
                    request.user = AnonymousUser()
                    email = register_form.cleaned_data.get("email") or ""
                    if User.objects.filter(email__iexact=email).exists():
                        logger.warning(
                            "auth: registration rejected: duplicate email race | ip=%s email_hash=%s",
                            _get_request_ip(request),
                            _hash_for_log(email),
                        )
                        register_form.add_error("email", DUPLICATE_EMAIL_MESSAGE)
                        show_register_step2 = False
                    else:
                        logger.exception("auth: registration integrity error")
                        raise
                else:
                    login(
                        request,
                        user,
                        backend="django.contrib.auth.backends.ModelBackend",
                    )
                    logger.info(
                        "auth: registration created | user=%s player=%s ip=%s",
                        user.pk,
                        player.pk,
                        _get_request_ip(request),
                    )
                    # Уведомления не должны мешать входу и редиректу:
                    # каждое обёрнуто в try/except внутри помощника.
                    email_sent = _send_registration_notifications(user, player)
                    messages.success(request, "Регистрация успешна! Добро пожаловать.")
                    if email_sent:
                        messages.info(
                            request,
                            "Мы отправили письмо для подтверждения email. "
                            "После подтверждения и заполнения профиля аккаунт "
                            "активируется автоматически.",
                        )
                    else:
                        logger.warning(
                            "auth: registration confirmation email not sent | user=%s",
                            user.pk,
                        )
                    return redirect(next_url or "home")
            else:
                _log_registration_rejected(request, register_form)
                # Если ошибка только в поле уровня силы (шаг 2),
                # а все поля шага 1 валидны, то оставляем пользователя на шаге 2.
                step1_fields = (
                    "first_name",
                    "last_name",
                    "birth_date",
                    "email",
                    "country",
                    "city",
                    "phone",
                    "password",
                    "password_confirm",
                    "agree_legal",
                    "agree_terms",
                )
                has_step1_errors = any(
                    field_name in register_form.errors for field_name in step1_fields
                )
                has_ntrp_errors = "ntrp_level" in register_form.errors
                show_register_step2 = bool(has_ntrp_errors and not has_step1_errors)
        elif request.POST.get("form_type") == "login" or (
            "username" in request.POST and "password" in request.POST
        ):
            # Форма входа
            active_mode = "login"
            login_form = EmailAuthenticationForm(request, data=request.POST)
            if login_form.is_valid():
                user = login_form.get_user()
                login(request, user)
                logger.info(
                    "auth: login success | user=%s ip=%s",
                    user.pk,
                    _get_request_ip(request),
                )
                messages.success(
                    request, f"Добро пожаловать, {user.get_full_name() or user.email}!"
                )
                return redirect(next_url or "home")
            logger.warning(
                "auth: login rejected | ip=%s user_hash=%s errors=%s",
                _get_request_ip(request),
                _hash_for_log(str(request.POST.get("username") or "")),
                ",".join(sorted(login_form.errors)),
            )

    # Инициализируем формы если они не были созданы выше
    if register_form is None:
        register_form = UserRegistrationForm()
    if login_form is None:
        login_form = EmailAuthenticationForm(request)

    # Сводка ошибок собирается здесь, чтобы шаблон не показывал пустой блок
    # при ошибке уровня формы (например, при срабатывании лимита попыток).
    register_error_summary: list[dict[str, str]] = []
    if register_form.is_bound:
        for field in register_form:
            for error in field.errors:
                register_error_summary.append(
                    {
                        "anchor": f"field-{field.name}",
                        "label": str(field.label) or "Согласие",
                        "message": str(error),
                    }
                )

    email_delivery_banner = EmailDeliveryBanner.load()
    return render(
        request,
        "users/auth.html",
        {
            "register_form": register_form,
            "register_error_summary": register_error_summary,
            "login_form": login_form,
            "active_mode": active_mode,
            "show_register_step2": show_register_step2,
            "next_url": next_url,
            "email_delivery_banner_enabled": email_delivery_banner.is_enabled,
            "email_delivery_banner_text": email_delivery_banner.message,
        },
    )


def register(request):
    """Редирект на объединённую страницу авторизации в режиме регистрации."""
    return redirect(
        append_next(reverse("auth") + "?mode=register", get_safe_next_url(request))
    )


def login_view(request):
    """Редирект на объединённую страницу авторизации в режиме входа."""
    return redirect(
        append_next(reverse("auth") + "?mode=login", get_safe_next_url(request))
    )


def _viewer_can_see_player_contacts(viewer: Any, player: Player) -> bool:
    """Разрешить внешние контакты владельцу, персоналу и участникам общего матча.

    Контакты игрока не должны быть обходным путём для связи до создания матча,
    поэтому посторонним зрителям профиля они не показываются.
    """
    if not getattr(viewer, "is_authenticated", False):
        return False
    if viewer == player.user or getattr(viewer, "is_staff", False):
        return True
    viewer_player = getattr(viewer, "player", None)
    if viewer_player is None:
        return False
    from apps.tournaments.models import Match

    viewer_side = (
        Q(player1=viewer_player)
        | Q(player2=viewer_player)
        | Q(team1__player1=viewer_player)
        | Q(team1__player2=viewer_player)
        | Q(team2__player1=viewer_player)
        | Q(team2__player2=viewer_player)
    )
    player_side = (
        Q(player1=player)
        | Q(player2=player)
        | Q(team1__player1=player)
        | Q(team1__player2=player)
        | Q(team2__player1=player)
        | Q(team2__player2=player)
    )
    from apps.tournaments.retroactive import exclude_draft_retroactive_matches

    return bool(
        exclude_draft_retroactive_matches(
            Match.objects.filter(viewer_side).filter(player_side)
        )
        .exclude(status=Match.MatchStatus.CANCELLED)
        .exists()
    )


@login_required_with_message(
    "Профиль игрока доступен только для зарегистрированных пользователей."
)
def profile(request, pk):
    """User profile view."""
    player = get_object_or_404(
        Player.objects.select_related(
            "user", "user__subscription", "user__subscription__tier"
        ),
        pk=pk,
    )
    is_profile_owner = request.user == player.user
    can_view_profile_stats = _can_view_profile_stats(request.user, player)

    from apps.core.sports import Sport, parse_sport_filter, sport_code
    from apps.tournaments.models import Match
    from apps.tournaments.utils import (
        get_player_trophies,
        order_player_matches_for_display,
    )
    from apps.users.sport_rating import apply_profile_to_player, get_sport_profile

    profile_sport = parse_sport_filter(request.GET.get("sport"))
    if profile_sport == "all":
        profile_sport = Sport.TENNIS
    profile_sport = sport_code(profile_sport)
    player._profile_sport = profile_sport

    from apps.tournaments.retroactive import exclude_draft_retroactive_matches

    all_matches_qs = order_player_matches_for_display(
        exclude_draft_retroactive_matches(
            Match.objects.filter(
                Q(player1=player)
                | Q(player2=player)
                | Q(team1__player1=player)
                | Q(team1__player2=player)
                | Q(team2__player1=player)
                | Q(team2__player2=player)
            )
        )
        .select_related(
            "tournament",
            "tournament__club",
            "player1",
            "player2",
            "winner",
            "team1",
            "team2",
            "winner_team",
        )
        .filter(tournament__club__isnull=True)
        .filter(sport=profile_sport)
    )

    # ---------- Фильтрация по месяцу/году/статусу ----------
    filter_year = request.GET.get("year")
    filter_month = request.GET.get("month")
    filter_status = request.GET.get("status")

    # Допустимые годы из реальных данных
    from django.db.models import Max, Min

    date_range = all_matches_qs.aggregate(
        min_date=Min("effective_date"),
        max_date=Max("effective_date"),
    )
    min_date = date_range["min_date"]
    max_date = date_range["max_date"]

    available_years: list[int] = []
    if min_date and max_date:
        available_years = list(range(max_date.year, min_date.year - 1, -1))

    # Применение фильтров
    active_year: int | None = None
    active_month: int | None = None
    active_status: str | None = None

    if filter_year:
        try:
            active_year = int(filter_year)
        except (ValueError, TypeError):
            active_year = None

    if filter_month:
        try:
            active_month = int(filter_month)
            if not (1 <= active_month <= 12):
                active_month = None
        except (ValueError, TypeError):
            active_month = None

    if filter_status:
        # Проверяем что статус валидный
        valid_statuses = [s[0] for s in Match.MatchStatus.choices]
        if filter_status in valid_statuses:
            active_status = filter_status

    if active_year:
        all_matches_qs = all_matches_qs.filter(effective_date__year=active_year)
    if active_month and active_year:
        all_matches_qs = all_matches_qs.filter(effective_date__month=active_month)
    if active_status:
        all_matches_qs = all_matches_qs.filter(status=active_status)

    recent_matches = all_matches_qs

    MONTHS_RU = [
        (1, "Январь"),
        (2, "Февраль"),
        (3, "Март"),
        (4, "Апрель"),
        (5, "Май"),
        (6, "Июнь"),
        (7, "Июль"),
        (8, "Август"),
        (9, "Сентябрь"),
        (10, "Октябрь"),
        (11, "Ноябрь"),
        (12, "Декабрь"),
    ]

    progress_data = (
        _get_profile_progress_data(player, platform_only=True, sport=profile_sport)
        if can_view_profile_stats
        else []
    )

    # Сохранённый способ оплаты для автопродления подписки (если владелец профиля).
    subscription_autopay_card = None
    if is_profile_owner:
        try:
            from apps.payments.models import SavedPaymentMethod

            subscription_autopay_card = (
                SavedPaymentMethod.objects.filter(
                    user=player.user,
                    club__isnull=True,
                    is_active=True,
                    is_default_for_subscriptions=True,
                )
                .order_by("-created_at")
                .first()
            )
        except Exception:
            subscription_autopay_card = None

    # Собираем данные о сезонных очках по датам
    def _get_season_points_data(player: Player, sport: str) -> list[dict[str, Any]]:
        """Собрать данные о сезонных очках по датам для графика."""
        from apps.tournaments.models import TournamentPlayerResult
        from apps.tournaments.season_utils import get_current_season

        current_season = get_current_season()
        # Получаем все результаты турниров игрока за текущий сезон
        fan_results = (
            TournamentPlayerResult.objects.filter(
                player=player,
                tournament__status="completed",
                tournament__club__isnull=True,
                tournament__sport=sport,
            )
            .select_related("tournament")
            .order_by(
                "tournament__end_date", "tournament__start_date", "tournament__pk"
            )
        )

        # Фильтруем только результаты за текущий сезон
        season_year = current_season.year

        events: list[tuple[date, int]] = []  # (date, points)

        for r in fan_results:
            tourn_date = r.tournament.end_date or r.tournament.start_date
            if not tourn_date:
                continue

            # Проверяем, что турнир в текущем сезоне
            if current_season.name == "Зима":
                # Зима: октябрь (год начала) - апрель (год начала + 1)
                if tourn_date.month >= 10 and tourn_date.year == season_year:
                    events.append((tourn_date, r.fan_points))
                elif tourn_date.month <= 4 and tourn_date.year == season_year + 1:
                    events.append((tourn_date, r.fan_points))
            else:  # Лето
                # Лето: май - сентябрь (один год)
                if (
                    tourn_date.month >= 5
                    and tourn_date.month <= 9
                    and tourn_date.year == season_year
                ):
                    events.append((tourn_date, r.fan_points))

        events.sort(key=lambda x: x[0])

        # Строим кумулятивный ряд
        start_date = current_season.start_month
        start_year = (
            season_year
            if current_season.name == "Лето" or start_date == 10
            else season_year + 1
        )
        if start_date == 10:  # Зима начинается в октябре
            season_start = date(start_year, 10, 1)
        else:  # Лето начинается в мае
            season_start = date(start_year, 5, 1)

        result = [{"date": season_start.isoformat(), "season_points": 0}]
        cum_points = 0

        for event_date, points in events:
            cum_points += points
            result.append(
                {
                    "date": event_date.isoformat(),
                    "season_points": cum_points,
                }
            )

        # Добавляем текущую дату с актуальными очками
        today = timezone.now().date()
        try:
            if sport == Sport.PADEL:
                from apps.tournaments.models import SportSeasonPoints

                sport_row = SportSeasonPoints.objects.filter(
                    player=player,
                    sport=Sport.PADEL,
                    season_name=current_season.name,
                    season_year=current_season.year,
                ).first()
                current_points = (
                    sport_row.current_season_points if sport_row is not None else 0
                )
            else:
                season_points_obj = player.season_points
                if (
                    season_points_obj.season_name == current_season.name
                    and season_points_obj.season_year == current_season.year
                ):
                    current_points = season_points_obj.current_season_points
                else:
                    current_points = 0
        except Exception:
            current_points = 0

        if not result or result[-1]["date"] != today.isoformat():
            result.append(
                {
                    "date": today.isoformat(),
                    "season_points": current_points,
                }
            )
        else:
            result[-1]["season_points"] = current_points

        return result

    season_points_data = (
        _get_season_points_data(player, profile_sport) if can_view_profile_stats else []
    )

    # Получаем сезонные очки
    from types import SimpleNamespace

    from apps.tournaments.models import SeasonArchive, SeasonPoints, SportSeasonPoints
    from apps.tournaments.season_utils import get_current_season, get_season_display

    current_season = get_current_season()
    if profile_sport == Sport.PADEL:
        padel_season = SportSeasonPoints.objects.filter(
            player=player,
            sport=Sport.PADEL,
            season_name=current_season.name,
            season_year=current_season.year,
        ).first()
        season_points = SimpleNamespace(
            current_season_points=(
                padel_season.current_season_points if padel_season is not None else 0
            )
        )
    else:
        try:
            season_points = player.season_points
            # Проверяем, что сезон совпадает
            if (
                season_points.season_name != current_season.name
                or season_points.season_year != current_season.year
            ):
                # Один SeasonPoints на игрока (OneToOne): при смене сезона обновляем строку
                season_points.current_season_points = 0
                season_points.season_name = current_season.name
                season_points.season_year = current_season.year
                season_points.save(
                    update_fields=[
                        "current_season_points",
                        "season_name",
                        "season_year",
                    ]
                )
        except SeasonPoints.DoesNotExist:
            season_points = SeasonPoints.objects.create(
                player=player,
                current_season_points=0,
                season_name=current_season.name,
                season_year=current_season.year,
            )

    current_season_display = get_season_display(current_season)

    # Получаем архивные результаты (чемпионские бейджи)
    season_championships = SeasonArchive.objects.filter(
        player=player,
        final_rank=1,
        sport=profile_sport,
    ).order_by("-season_year", "-season_name")

    subscription_usage_percent = 0
    if getattr(player.user, "subscription", None):
        sub = player.user.subscription
        tier = getattr(sub, "tier", None)
        max_t = getattr(tier, "fancoin_per_purchase", None) if tier else None
        if max_t and max_t > 0:
            subscription_usage_percent = min(
                100,
                int(100 * min(sub.get_fancoin_balance(), max_t) / max_t),
            )

    telegram_user_bot_connected = False
    telegram_bot_username = ""
    if request.user.is_authenticated and is_profile_owner:
        try:
            link = request.user.telegram_link
            telegram_user_bot_connected = link.user_bot_chat_id is not None
        except UserTelegramLink.DoesNotExist:
            pass
        if telegram_user_bot_connected:
            from apps.telegram_bot.telegram_http import is_telegram_api_enabled

            if is_telegram_api_enabled():
                try:
                    from apps.telegram_bot import services as bot_services

                    telegram_bot_username = bot_services.get_bot_username() or ""
                except Exception:
                    pass

    player_skills_data = None
    if can_view_profile_stats:
        try:
            from apps.player_ratings.services import get_player_skills

            player_skills_data = get_player_skills(
                player,
                request.user,
                include_lowest_three=True,
                sport=profile_sport,
            )
        except Exception:
            pass

    is_rating_visible = bool(player.is_verified or player.avatar)

    player_trophies = get_player_trophies(player, sport=profile_sport)

    has_padel_profile = False
    if profile_sport == Sport.PADEL:
        padel_profile = get_sport_profile(player, Sport.PADEL)
        has_padel_profile = padel_entry_complete(player)
        if has_padel_profile and padel_profile is not None:
            apply_profile_to_player(player, padel_profile)

    context = {
        "player": player,
        "player_trophies": player_trophies,
        "recent_matches": recent_matches,
        "profile_progress_data": progress_data,
        "subscription_usage_percent": subscription_usage_percent,
        "telegram_user_bot_connected": telegram_user_bot_connected,
        "telegram_bot_username": telegram_bot_username,
        "available_years": available_years,
        "months_ru": MONTHS_RU,
        "active_year": active_year,
        "active_month": active_month,
        "active_status": active_status,
        "match_statuses": Match.MatchStatus.choices,
        "season_points": season_points,
        "current_season_display": current_season_display,
        "season_points_data": season_points_data,
        "season_championships": season_championships,
        "player_skills_data": player_skills_data,
        "is_profile_owner": is_profile_owner,
        "can_view_profile_stats": can_view_profile_stats,
        "can_view_player_contacts": _viewer_can_see_player_contacts(
            request.user, player
        ),
        "subscription_autopay_card": subscription_autopay_card,
        "is_rating_visible": is_rating_visible,
        "current_sport": profile_sport,
        "sport_choices": Sport.choices,
        "has_padel_profile": has_padel_profile,
        "padel_level_choices": PADEL_LEVEL_CHOICES,
    }
    return render(request, "users/profile.html", context)


def _get_telegram_bot_connection_context(user) -> dict[str, str | bool]:
    from apps.telegram_bot.telegram_http import is_telegram_api_enabled

    telegram_user_bot_connected = False
    telegram_bot_username = ""

    try:
        link = user.telegram_link
        telegram_user_bot_connected = link.user_bot_chat_id is not None
    except UserTelegramLink.DoesNotExist:
        pass

    if telegram_user_bot_connected and is_telegram_api_enabled():
        try:
            from apps.telegram_bot import services as bot_services

            telegram_bot_username = bot_services.get_bot_username() or ""
        except Exception:
            pass

    return {
        "telegram_user_bot_connected": telegram_user_bot_connected,
        "telegram_bot_username": telegram_bot_username,
        "telegram_api_enabled": is_telegram_api_enabled(),
    }


@login_required
@transaction.atomic
def profile_edit(request):
    """Отобразить и сохранить настройки профиля пользователя.

    Args:
        request (HttpRequest): HTTP-запрос текущего пользователя.

    Returns:
        HttpResponse: Страница редактирования профиля или редирект после сохранения.
    """
    from .social_connections import connection_providers

    try:
        player = request.user.player
    except Player.DoesNotExist:
        player = Player.objects.create(user=request.user)

    # Профиль часто открывается принудительно с другой страницы (например,
    # с регистрации на турнир) — после сохранения возвращаем человека туда же.
    next_url = get_safe_next_url(request)

    if request.method == "POST":
        user = User.objects.select_for_update().get(pk=request.user.pk)
        player = Player.objects.select_for_update().get(pk=player.pk)
        form = PlayerProfileForm(
            request.POST, request.FILES, instance=player, user=user
        )
        if form.is_valid():
            form.save()
            level = form.cleaned_data.get("ntrp_level")
            if level is not None:
                from .onboarding import set_initial_strength

                set_initial_strength(player.pk, level)
            player.refresh_from_db()
            try_auto_verify(player)
            messages.success(request, "Профиль обновлён.")
            if next_url:
                return redirect(next_url)
            return redirect("profile", pk=player.pk)
    else:
        form = PlayerProfileForm(instance=player, user=request.user)

    return render(
        request,
        "users/profile_edit.html",
        {
            "form": form,
            "next_url": next_url,
            "connection_providers": connection_providers(request.user),
        },
    )


@login_required
def notifications(request: HttpRequest) -> HttpResponse:
    """Лента уведомлений пользователя.

    Непрочитанные помечаются прочитанными при открытии. В этой отрисовке
    они ещё показаны как новые, чтобы было видно, что пришло с прошлого визита.

    Args:
        request: Авторизованный запрос владельца ленты.

    Returns:
        Лента и постоянно доступная панель настроек уведомлений.
    """
    notes = list(
        Notification.objects.filter(user=request.user, is_visible=True).order_by(
            "-created_at"
        )
    )
    unread_ids = {note.pk for note in notes if not note.is_read}
    if unread_ids:
        Notification.objects.filter(pk__in=unread_ids).update(is_read=True)
        invalidate_unread_notifications_cache(request.user.pk)
    return render(
        request,
        "users/notifications.html",
        {
            **build_inbox_context(notes, unread_ids=unread_ids),
            **(
                settings_context(request)
                if settings.NOTIFICATION_CENTER_ENABLED
                else {}
            ),
            "notification_center_enabled": settings.NOTIFICATION_CENTER_ENABLED,
        },
    )


def verify_email_confirm(request, token: str):
    """Подтвердить email по токену.

    Args:
        request: HTTP-запрос.
        token (str): Токен подтверждения email.

    Returns:
        HttpResponse: Редирект на профиль или страницу входа.
    """
    verification = (
        EmailVerificationToken.objects.select_related("user")
        .filter(token=token)
        .first()
    )
    if verification is None:
        messages.error(request, "Ссылка подтверждения недействительна.")
        return redirect("login")
    if verification.expires_at <= timezone.now():
        messages.error(request, "Срок действия ссылки истёк.")
        return redirect("login")
    with transaction.atomic():
        # Смена адреса гасит ссылки под той же блокировкой, поэтому старая
        # ссылка не подтвердит новый адрес.
        user = User.objects.select_for_update().get(pk=verification.user_id)
        is_consumed = EmailVerificationToken.objects.filter(
            pk=verification.pk, used_at__isnull=True
        ).update(used_at=timezone.now())
        if is_consumed:
            user.email_verified = True
            user.save(update_fields=["email_verified"])
    if not is_consumed:
        messages.info(request, "Этот токен уже был использован.")
        return redirect("login")
    messages.success(request, "Email успешно подтверждён.")
    player = getattr(user, "player", None)
    try_auto_verify(player)
    if player is not None:
        return redirect("profile", pk=player.pk)
    return redirect("login")


@login_required
@require_POST
def verify_email_resend(request):
    """Повторно отправить письмо подтверждения email с rate limit.

    Args:
        request: HTTP-запрос.

    Returns:
        HttpResponse: Редирект обратно в профиль пользователя.
    """
    if not request.user.email:
        messages.info(request, "Сначала укажите email в профиле.")
        return redirect("profile_edit")
    cache_key = f"verify_email_resend:{request.user.pk}"
    if cache.get(cache_key):
        messages.warning(
            request,
            "Письмо уже отправлялось недавно. Попробуйте снова через минуту.",
        )
    else:
        cache.set(cache_key, "1", timeout=60)
        try:
            from apps.core.email_service import send_email_verification

            send_email_verification(request.user)
            messages.success(request, "Письмо для подтверждения email отправлено.")
        except Exception:
            logger.exception(
                "send_email_verification failed | user=%s",
                request.user.pk,
            )
            messages.error(
                request,
                "Не удалось отправить письмо подтверждения. Попробуйте позже.",
            )
    player = getattr(request.user, "player", None)
    if player is not None:
        return redirect("profile", pk=player.pk)
    return redirect("home")


def ntrp_test(request):
    """Public strength level test page.

    Note: Test result can only be saved during registration.
    For registered users, the test is informational only and does not affect their rating.
    """
    # Test can only be saved during registration (via auth view), not after
    can_save = False
    logger.info("ntrp_test: page request, can_save=%s", can_save)
    return render(request, "users/ntrp_test.html", {"can_save": can_save})


@login_required
def padel_strength(request):
    """Задать стартовый уровень падела один раз или показать уже зафиксированный."""
    player = getattr(request.user, "player", None)
    if player is None:
        messages.error(request, "Сначала заполните профиль игрока.")
        return redirect("profile_edit")
    profile = get_sport_profile(player, Sport.PADEL)
    entry_complete = padel_entry_complete(player)
    level = profile.ntrp_level if profile is not None else Decimal("1.5")
    points = int(profile.total_points) if profile is not None else 0
    profile_padel_url = f"{reverse('profile', kwargs={'pk': player.pk})}?sport=padel"
    next_url = get_safe_next_url(request, fallback=profile_padel_url)
    if request.method == "POST":
        if entry_complete:
            messages.error(
                request,
                "Стартовый уровень падела уже задан. Дальше он меняется по матчам или через администратора TennisFan.",
            )
        else:
            raw = (request.POST.get("level") or "").replace(",", ".")
            try:
                submitted = Decimal(raw)
            except InvalidOperation:
                messages.error(request, "Укажите уровень числом от 1.5 до 7.0.")
            else:
                try:
                    profile = set_padel_strength(player, submitted)
                except PadelStrengthAlreadySet:
                    messages.error(
                        request,
                        "Стартовый уровень падела уже задан. Дальше он меняется по матчам или через администратора TennisFan.",
                    )
                    entry_complete = True
                except ValueError:
                    messages.error(request, "Уровень должен быть от 1.5 до 7.0.")
                else:
                    messages.success(request, "Уровень силы в паделе сохранён.")
                    return redirect(next_url)
    return render(
        request,
        "users/padel_strength.html",
        {
            "level": level,
            "points": points,
            "entry_complete": entry_complete,
            "level_choices": PADEL_LEVEL_CHOICES,
            "next_url": next_url,
            "player_id": player.pk,
        },
    )


@login_required
@require_POST
def save_ntrp(request: HttpRequest) -> JsonResponse:
    """Однократно сохранить стартовый уровень тенниса после регистрации."""
    from .onboarding import StrengthAlreadySet, set_initial_strength

    try:
        payload = json.loads(request.body)
        if not isinstance(payload, dict):
            raise ValueError
        level = Decimal(str(payload.get("ntrp_level", "")).replace(",", "."))
        player = Player.objects.get(user=request.user)
    except (ValueError, InvalidOperation, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "invalid_level"}, status=400)
    except Player.DoesNotExist:
        return JsonResponse({"ok": False, "error": "player_not_found"}, status=404)
    try:
        set_initial_strength(player.pk, level)
    except StrengthAlreadySet as exc:
        return JsonResponse(
            {"ok": False, "error": "test_already_saved", "message": str(exc)},
            status=403,
        )
    except ValueError as exc:
        return JsonResponse(
            {"ok": False, "error": "invalid_level", "message": str(exc)}, status=400
        )
    return JsonResponse({"ok": True, "ntrp_level": f"{level:.2f}"})
