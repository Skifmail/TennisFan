import logging
from typing import Any

from django.db.models.signals import m2m_changed, post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone

from apps.notifications.services import create_notification

from .fan import (
    _is_fan,
    advance_winner_and_award_loser,
    ensure_consolation_created,
    finalize_tournament,
)
from .manual_pairing import maybe_autoadvance_manual
from .models import (
    Match,
    MatchResultProposal,
    Tournament,
    TournamentFormat,
    TournamentTeam,
)
from .olympic_consolation import (
    _is_olympic,
    advance_winner_olympic,
    ensure_consolation_created_for_round,
)
from .proposal_service import apply_proposal
from .round_robin import _is_round_robin, check_and_finalize_if_complete
from .tvd import (
    TVD_STAGE_GROUP,
    _is_tvd,
)
from .tvd import (
    advance_winner as tvd_advance_winner,
)
from .tvd import (
    check_and_finalize as tvd_check_and_finalize,
)
from .tvd import (
    recalculate_group_standings as tvd_recalculate_group_standings,
)

logger = logging.getLogger(__name__)


def _handle_manual_bracket_completion(
    tournament: Tournament | None,
    match: Match,
    *,
    skip_points: bool,
    mutual_no_show: bool,
) -> bool:
    """Продолжить турнир с ручным формированием пар после результата матча.

    Args:
        tournament: Турнир матча.
        match: Завершённый матч.
        skip_points: Не начислять очки за победу.
        mutual_no_show: Обе стороны не явились.

    Returns:
        bool: True, если турнир использует ручной режим и обработан здесь.
    """
    if tournament is None or not tournament.uses_manual_pairing():
        return False
    from .manual_stages import handle_result, has_manual_stages

    if has_manual_stages(tournament):
        handle_result(tournament, match)
        return True
    if match.is_consolation:
        return True
    if tournament.format == TournamentFormat.SINGLE_ELIMINATION:
        if not mutual_no_show:
            advance_winner_and_award_loser(match, skip_points=skip_points)
        maybe_autoadvance_manual(tournament)
    elif tournament.format == TournamentFormat.ROUND_ROBIN:
        check_and_finalize_if_complete(tournament)
    return True


_MATCH_RESULT_FIELDS: tuple[str, ...] = (
    "winner_id",
    "winner_team_id",
    "player1_set1",
    "player2_set1",
    "player1_set2",
    "player2_set2",
    "player1_set3",
    "player2_set3",
    "is_nonstandard_score",
    "status",
    "walkover_no_show_side1",
    "walkover_no_show_side2",
)


def _match_result_snapshot(match: Match) -> dict[str, Any]:
    """Снимок полей результата матча для отката при редактировании.

    Args:
        match: Матч до сохранения изменений.

    Returns:
        Словарь с полями результата и дельтами рейтинга.
    """
    return {
        field_name: getattr(match, field_name) for field_name in _MATCH_RESULT_FIELDS
    } | {
        "rating_delta_player1": match.rating_delta_player1,
        "rating_delta_player2": match.rating_delta_player2,
        "rating_status": match.rating_status,
        "draw": match.is_sparring_draw(),
        "is_walkover_loss": match.is_walkover_loss(),
    }


def _match_result_changed(old: Match, new: Match) -> bool:
    """Проверить, изменился ли результат завершённого матча.

    Args:
        old: Состояние матча до сохранения.
        new: Сохраняемое состояние матча.

    Returns:
        True, если изменились счёт, победитель или статус.
    """
    return any(
        getattr(old, field_name) != getattr(new, field_name)
        for field_name in _MATCH_RESULT_FIELDS
    )


def _revert_player_rating(player: Any, delta: float, sport: str | None = None) -> None:
    """Откатить FAN-рейтинг игрока на величину прежней дельты матча.

    Args:
        player: Игрок.
        delta: Ранее применённая дельта рейтинга за этот матч.
        sport: Вид спорта матча. Пустое значение — теннис.

    Returns:
        None
    """
    from apps.core.sports import Sport
    from apps.users.sport_rating import commit_rating, rating_points

    if not player or getattr(player, "is_bye", False) or not delta:
        return
    sport_code = sport or Sport.TENNIS
    if sport_code != Sport.PADEL:
        player.refresh_from_db(
            fields=["total_points", "hidden_rating", "skill_level", "ntrp_level"]
        )
    current = rating_points(player, sport_code)
    commit_rating(player, max(0.0, current - float(delta)), sport_code)


def _revert_match_result_effects(snapshot: dict[str, Any], match: Match) -> None:
    """Откатить рейтинг и matches_won перед пересчётом отредактированного матча.

    Args:
        snapshot: Снимок результата до редактирования.
        match: Актуальное состояние матча после сохранения.

    Returns:
        None
    """
    from apps.users.sport_rating import adjust_wins

    from .utils import get_match_participants, get_match_player_side

    old_winner_id = snapshot.get("winner_id")
    for player in sorted(get_match_participants(match), key=lambda player: player.pk):
        if player.is_bye:
            continue
        side = get_match_player_side(match, player)
        if side is None:
            continue
        if match.team1_id and match.team2_id:
            team_id = match.team1_id if side == 1 else match.team2_id
            old_won = snapshot.get("winner_team_id") == team_id
            new_won = match.winner_team_id == team_id
        else:
            side_ids = (
                (match.player1_id, match.partner1_id)
                if side == 1
                else (match.player2_id, match.partner2_id)
            )
            old_won = old_winner_id is not None and old_winner_id in side_ids
            new_won = match.winner_id is not None and match.winner_id in side_ids
        delta = float(snapshot.get(f"rating_delta_player{side}") or 0.0)
        had_old_winner = (
            snapshot.get("winner_team_id") is not None
            if (match.team1_id and match.team2_id)
            else old_winner_id is not None
        )
        if snapshot.get("is_walkover_loss") and had_old_winner and not old_won:
            delta -= 40.0
        _revert_player_rating(player, delta, match.sport)
        adjust_wins(player, match.sport, int(new_won) - int(old_won))


@receiver(post_save, sender=Match)
def notify_telegram_match_created(
    sender: type[Match], instance: Match, created: bool, **kwargs: Any
) -> None:
    """Сохранить обязательные уведомления в транзакции создания матча, не подавляя отказ."""
    if not created:
        return
    if instance.tournament_id and getattr(instance.tournament, "is_retroactive", False):
        return
    if instance.manual_stage_id and not (instance.player1_id and instance.player2_id):
        return
    if not instance.player1_id and not instance.team1_id:
        return
    if instance.is_bye_match():
        return
    from django.urls import reverse

    from apps.telegram_bot.notifications import notify_match_created
    from apps.tournaments.utils import (
        get_match_opponents_for_player,
        get_match_participants,
        get_opponents_contacts_short,
    )

    notify_match_created(instance)
    deadline_str = (
        instance.deadline.strftime("%d.%m.%Y %H:%M")
        if instance.deadline
        else "не указан"
    )
    url = reverse("match_detail", args=[instance.pk])
    participants = sorted(
        (
            player
            for player in get_match_participants(instance)
            if not player.is_bye and player.user_id
        ),
        key=lambda player: player.pk,
    )
    for player in participants:
        opponents = get_match_opponents_for_player(instance, player)
        contacts = get_opponents_contacts_short(opponents)
        msg = (
            f"Новый матч: {instance.get_player1_display()} — {instance.get_player2_display()}. "
            f"Дедлайн: {deadline_str}. Контакты соперника: {contacts}. Подробнее в «Мои матчи»."
        )
        if len(msg) > 255:
            msg = msg[:252] + "..."
        create_notification(
            user=player.user, message=msg, url=url, event_key="match.created"
        )


@receiver(pre_save, sender=Match)
def prepare_match_completion(
    sender: type[Match], instance: Match, **kwargs: Any
) -> None:
    """Определить переход результата по уже заблокированному матчу и защитить повтор."""
    instance._result_changed = False
    instance._old_match_snapshot = None

    if instance.pk:
        try:
            old_instance = Match.objects.get(pk=instance.pk)
            instance._old_status = old_instance.status
            was_completed = old_instance.status in [
                Match.MatchStatus.COMPLETED,
                Match.MatchStatus.WALKOVER,
            ]
            if was_completed and _match_result_changed(old_instance, instance):
                instance._result_changed = True
                instance._old_match_snapshot = _match_result_snapshot(old_instance)
                if old_instance.rating_status == Match.RatingCalcStatus.CALCULATED:
                    instance.rating_status = Match.RatingCalcStatus.PENDING
            elif was_completed and getattr(instance, "_force_wo_recalc", False):
                instance._result_changed = True
                instance._old_match_snapshot = _match_result_snapshot(old_instance)
                instance.rating_status = Match.RatingCalcStatus.PENDING
            elif (
                was_completed
                and old_instance.rating_status == Match.RatingCalcStatus.CALCULATED
            ):
                # Старая копия pending с тем же результатом не может сбросить
                # однократность расчёта и затереть сохранённые дельты.
                instance.rating_status = old_instance.rating_status
                instance.rating_delta_player1 = old_instance.rating_delta_player1
                instance.rating_delta_player2 = old_instance.rating_delta_player2
                instance.completed_datetime = old_instance.completed_datetime
        except Match.DoesNotExist:
            instance._old_status = None
    else:
        instance._old_status = None

    # If match is transitioning to completed, mark for FAN calculation
    if instance.status in [Match.MatchStatus.COMPLETED, Match.MatchStatus.WALKOVER]:
        old_status = getattr(instance, "_old_status", None)
        was_completed = old_status in [
            Match.MatchStatus.COMPLETED,
            Match.MatchStatus.WALKOVER,
        ]
        if instance.is_sparring_draw():
            instance.rating_status = Match.RatingCalcStatus.NOT_APPLICABLE
            instance.rating_delta_player1 = instance.rating_delta_player2 = 0
        elif instance.is_friendly_sparring():
            instance.rating_status = Match.RatingCalcStatus.NOT_APPLICABLE
        elif not was_completed:
            if instance.rating_status == Match.RatingCalcStatus.NOT_APPLICABLE:
                if not instance.is_deadline_auto_rt():
                    instance.rating_status = Match.RatingCalcStatus.PENDING
        if not was_completed:
            if not instance.completed_datetime:
                instance.completed_datetime = timezone.now()


@receiver(post_save, sender=Match)
def update_player_stats(sender, instance, created, **kwargs):
    """
    Update matches_played / matches_won when match is completed.
    Apply shadow FAN rating calculation to hidden_rating.
    """
    old_status = getattr(instance, "_old_status", None)
    is_completed = instance.status in [
        Match.MatchStatus.COMPLETED,
        Match.MatchStatus.WALKOVER,
    ]
    was_completed = old_status in [
        Match.MatchStatus.COMPLETED,
        Match.MatchStatus.WALKOVER,
    ]

    logger.debug(
        "Match %s: status=%s, old_status=%s, is_completed=%s, was_completed=%s",
        instance.pk,
        instance.status,
        old_status,
        is_completed,
        was_completed,
    )

    already_processed = instance.rating_status == Match.RatingCalcStatus.CALCULATED
    result_changed = bool(getattr(instance, "_result_changed", False))

    if instance.manual_stage_id and not (instance.player1_id and instance.player2_id):
        # Проход без игры не является сыгранным матчем и не даёт статистику.
        return

    if not is_completed:
        logger.debug("Match %s: skipping - not completed", instance.pk)
        return

    # Перезагружаем матч с связанными объектами для правильной работы
    match = Match.objects.select_related(
        "player1",
        "player2",
        "partner1",
        "partner2",
        "winner",
        "tournament",
        "tvd_group",
        "team1__player1",
        "team1__player2",
        "team2__player1",
        "team2__player2",
        "winner_team__player1",
        "winner_team__player2",
        "sparring_response__sparring_request",
    ).get(pk=instance.pk)
    if hasattr(instance, "_no_show_penalty"):
        match._no_show_penalty = instance._no_show_penalty
    if hasattr(instance, "_no_show_penalty_side1"):
        match._no_show_penalty_side1 = instance._no_show_penalty_side1
    if hasattr(instance, "_no_show_penalty_side2"):
        match._no_show_penalty_side2 = instance._no_show_penalty_side2

    winner = match.winner
    winner_team = match.winner_team
    t = match.tournament
    # Парный матч: по командам (team1/team2) или по парному спаррингу (player1/partner1 vs player2/partner2)
    is_doubles = bool(match.team1_id and match.team2_id) or match.is_doubles_sparring()
    mutual_no_show = match.is_mutual_no_show_walkover()

    logger.debug(
        "Match %s: winner=%s, winner_team=%s, is_doubles=%s, is_sparring=%s",
        match.pk,
        winner.pk if winner else None,
        winner_team.pk if winner_team else None,
        is_doubles,
        match.is_sparring(),
    )

    if match.is_sparring_draw():
        if match.is_friendly_sparring():
            return
        snapshot = instance._old_match_snapshot
        if snapshot and snapshot["rating_status"] == Match.RatingCalcStatus.CALCULATED:
            _revert_match_result_effects(snapshot, match)
        elif not was_completed or (snapshot and not snapshot["draw"]):
            from apps.tournaments.utils import get_match_participants
            from apps.users.sport_rating import record_match_played

            for player in get_match_participants(match):
                record_match_played(player, match.sport, won=False)
        return

    # Для парного спарринга winner есть, winner_team нет
    if not winner and not winner_team and not mutual_no_show:
        logger.warning(
            "Match %s: no winner or winner_team, skipping rating update", match.pk
        )
        return

    # Дружеский спарринг (одиночный и парный): не влияет на рейтинг и статистику
    if match.is_friendly_sparring():
        logger.info(
            "Match %s: friendly sparring, skipping stats and rating update",
            match.pk,
        )
        return

    if match.is_deadline_auto_rt():
        if was_completed:
            logger.debug(
                "Match %s: deadline auto RT already processed, skip",
                match.pk,
            )
            return
        logger.info(
            "Match %s: deadline auto RT, skip FAN, advance winner",
            match.pk,
        )
        skip_season_points = True
        if match.is_sparring():
            return
        if _handle_manual_bracket_completion(
            t,
            match,
            skip_points=skip_season_points,
            mutual_no_show=mutual_no_show,
        ):
            return
        if t and _is_olympic(t):
            advance_winner_olympic(match, skip_points=skip_season_points)
            if match.round_index >= 1 and not match.is_consolation:
                ensure_consolation_created_for_round(t, match.round_index)
        elif t and _is_fan(t):
            advance_winner_and_award_loser(match, skip_points=skip_season_points)
            if match.round_index == 1 and not match.is_consolation:
                ensure_consolation_created(t)
            finalize_tournament(t)
        elif t and _is_round_robin(t):
            check_and_finalize_if_complete(t)
        elif t and _is_tvd(t):
            if (
                getattr(match, "tvd_stage", None) == TVD_STAGE_GROUP
                and match.tvd_group_id
            ):
                tvd_recalculate_group_standings(match.tvd_group)
            else:
                tvd_advance_winner(match)
            tvd_check_and_finalize(t)
        return

    # Незавершённый турнир в режиме ручного ввода (черновик):
    # матчи не меняют рейтинг и статистику игроков до завершения турнира,
    # но продвижение по сетке (например, плей-офф) выполняется сразу.
    from .retroactive import is_draft_retroactive_tournament

    if is_draft_retroactive_tournament(t):
        if result_changed:
            snapshot = getattr(instance, "_old_match_snapshot", None)
            if snapshot and (
                snapshot.get("rating_status") == Match.RatingCalcStatus.CALCULATED
                or snapshot["draw"]
            ):
                logger.info(
                    "Match %s: recalculating previously calculated draft retroactive match",
                    match.pk,
                )
                _revert_match_result_effects(snapshot, match)
                _apply_fan_shadow(match)
        _walkover_loss = instance.is_walkover_loss()
        skip_season_points = _walkover_loss or instance.is_no_show_walkover()
        match._old_match_snapshot = getattr(instance, "_old_match_snapshot", None)
        _handle_manual_bracket_completion(
            t,
            match,
            skip_points=skip_season_points,
            mutual_no_show=mutual_no_show,
        )
        logger.debug(
            "Match %s: draft retroactive tournament %s, deferring stats/rating until completion",
            match.pk,
            t.slug if t else None,
        )
        return

    # Редактирование уже учтённого результата: откат + пересчёт без повторного +1 к matches_played
    if result_changed:
        snapshot = getattr(instance, "_old_match_snapshot", None)
        if snapshot and (
            snapshot.get("rating_status") == Match.RatingCalcStatus.CALCULATED
            or snapshot["draw"]
        ):
            logger.info("Match %s: recalculating after result edit", match.pk)
            _revert_match_result_effects(snapshot, match)
            _apply_fan_shadow(match)
            if t is not None:
                _walkover_loss = instance.is_walkover_loss()
                skip_season_points = _walkover_loss or instance.is_no_show_walkover()
                _handle_manual_bracket_completion(
                    t,
                    match,
                    skip_points=skip_season_points,
                    mutual_no_show=mutual_no_show,
                )
            return
        # Результат изменился, но рейтинг ещё не считался (типично: статус «Завершён» без победителя)
        logger.debug(
            "Match %s: result changed before first rating calc, continuing normal flow",
            match.pk,
        )

    # Повторная обработка: админ мог сначала сохранить статус «Завершён» без победителя,
    # а на следующем сохранении winner уже есть, но was_completed=True блокировал расчёт.
    if was_completed and already_processed:
        logger.debug(
            "Match %s: skipping - already completed and rating calculated",
            instance.pk,
        )
        return

    if was_completed and not already_processed:
        logger.info(
            "Match %s: re-processing completed match with pending rating",
            instance.pk,
        )

    _walkover_loss = instance.is_walkover_loss()
    skip_season_points = _walkover_loss or instance.is_no_show_walkover()

    # ------------------------------------------------------------------
    # 1) Update matches_played / matches_won for all formats
    # ------------------------------------------------------------------
    from apps.users.sport_rating import record_match_played

    sport = match.sport

    def _update_stats_singles(match):
        w = match.winner
        los = match.player2 if w == match.player1 else match.player1
        record_match_played(w, sport, won=True)
        record_match_played(los, sport, won=False)

    def _update_stats_doubles(match):
        wt = match.winner_team
        lt = match.team2 if wt == match.team1 else match.team1
        for p in (wt.player1, wt.player2):
            record_match_played(p, sport, won=True)
        for p in (lt.player1, lt.player2):
            record_match_played(p, sport, won=False)

    def _update_stats_doubles_sparring(match):
        win_side = (
            (match.player1, match.partner1)
            if winner in (match.player1, match.partner1)
            else (match.player2, match.partner2)
        )
        lose_side = (
            (match.player2, match.partner2)
            if winner in (match.player1, match.partner1)
            else (match.player1, match.partner1)
        )
        for p in win_side:
            record_match_played(p, sport, won=True)
        for p in lose_side:
            record_match_played(p, sport, won=False)

    def _update_stats_mutual_no_show(match):
        players = []
        if match.team1_id and match.team2_id:
            if match.team1:
                players.extend([match.team1.player1, match.team1.player2])
            if match.team2:
                players.extend([match.team2.player1, match.team2.player2])
        else:
            players.extend(
                [match.player1, match.player2, match.partner1, match.partner2]
            )
        for player in players:
            record_match_played(player, sport, won=False)

    if mutual_no_show:
        _update_stats_mutual_no_show(match)
    elif match.is_doubles_sparring():
        _update_stats_doubles_sparring(match)
    elif is_doubles:
        _update_stats_doubles(match)
    else:
        _update_stats_singles(match)

    # ------------------------------------------------------------------
    # 2) Shadow FAN calculation (updates hidden_rating immediately)
    # ------------------------------------------------------------------
    logger.debug("Match %s: applying FAN shadow calculation", match.pk)
    _apply_fan_shadow(match)

    # ------------------------------------------------------------------
    # 3) Format-specific bracket advancement (FAN / Olympic / Round Robin)
    # Только для турнирных матчей, не для спаррингов
    # ------------------------------------------------------------------
    if getattr(instance, "_retroactive_finalization", False):
        return
    if match.is_sparring():
        # Спарринговые матчи не участвуют в турнирной логике
        logger.debug("Match %s: sparring match, skipping tournament logic", match.pk)
        return

    if _handle_manual_bracket_completion(
        t,
        match,
        skip_points=skip_season_points,
        mutual_no_show=mutual_no_show,
    ):
        return

    if t and _is_olympic(t):
        if not mutual_no_show:
            advance_winner_olympic(match, skip_points=skip_season_points)
            if match.round_index >= 1 and not match.is_consolation:
                ensure_consolation_created_for_round(t, match.round_index)
    elif t and _is_fan(t):
        if not mutual_no_show:
            advance_winner_and_award_loser(match, skip_points=skip_season_points)
            if match.round_index == 1 and not match.is_consolation:
                ensure_consolation_created(t)
        finalize_tournament(t)
    elif t and _is_round_robin(t):
        check_and_finalize_if_complete(t)
    elif t and _is_tvd(t):
        if getattr(match, "tvd_stage", None) == TVD_STAGE_GROUP and match.tvd_group_id:
            tvd_recalculate_group_standings(match.tvd_group)
        elif not mutual_no_show:
            tvd_advance_winner(match)
        tvd_check_and_finalize(t)


def _apply_fixed_rating_delta(player, delta: float, sport: str | None = None) -> None:
    """Изменить рейтинг игрока на фиксированную дельту и обновить уровень силы.

    Args:
        player: Игрок или None (bye пропускается).
        delta: Изменение рейтинга (может быть отрицательным).
        sport: Вид спорта матча. Пустое значение — теннис.
    """
    from apps.core.sports import Sport
    from apps.users.sport_rating import commit_rating, rating_points

    if player is None or getattr(player, "is_bye", False):
        return
    sport_code = sport or Sport.TENNIS
    old_rating = rating_points(player, sport_code)
    new_rating = max(0.0, old_rating + float(delta))
    commit_rating(player, new_rating, sport_code)
    logger.info(
        "Player %s: фиксированная дельта рейтинга %.1f (%.1f -> %.1f)",
        player.pk,
        delta,
        old_rating,
        new_rating,
    )


def _apply_no_show_walkover_rating(match: Match) -> None:
    """Walkover (неявка) без игры: штраф отмеченным сторонам, без FAN."""
    from .rating import WALKOVER_NO_SHOW_PENALTY

    default = float(getattr(match, "_no_show_penalty", WALKOVER_NO_SHOW_PENALTY))
    side1, side2 = match.get_no_show_sides()
    penalty1 = float(
        getattr(match, "_no_show_penalty_side1", default if side1 else 0.0)
    )
    penalty2 = float(
        getattr(match, "_no_show_penalty_side2", default if side2 else 0.0)
    )
    if not side1 and not side2:
        # Старый односторонний WO: штраф проигравшему.
        if (
            match.winner_id == match.player1_id
            or match.winner_team_id == match.team1_id
        ):
            penalty1, penalty2 = 0.0, default
        else:
            penalty1, penalty2 = default, 0.0
    elif not side1:
        penalty1 = 0.0
    elif not side2:
        penalty2 = 0.0
    delta1 = -penalty1 if side1 or penalty1 else 0.0
    delta2 = -penalty2 if side2 or penalty2 else 0.0
    if not side1:
        delta1 = 0.0
    if not side2:
        delta2 = 0.0
    is_doubles_sparring = bool(match.partner1_id and match.partner2_id)
    is_doubles = bool(match.team1_id and match.team2_id) or is_doubles_sparring

    if is_doubles_sparring:
        for player in (match.player1, match.partner1):
            _apply_fixed_rating_delta(player, delta1, match.sport)
        for player in (match.player2, match.partner2):
            _apply_fixed_rating_delta(player, delta2, match.sport)
    elif is_doubles:
        if match.team1:
            for player in (match.team1.player1, match.team1.player2):
                _apply_fixed_rating_delta(player, delta1, match.sport)
        if match.team2:
            for player in (match.team2.player1, match.team2.player2):
                _apply_fixed_rating_delta(player, delta2, match.sport)
    else:
        _apply_fixed_rating_delta(match.player1, delta1, match.sport)
        _apply_fixed_rating_delta(match.player2, delta2, match.sport)

    Match.objects.filter(pk=match.pk).update(
        rating_delta_player1=delta1,
        rating_delta_player2=delta2,
        rating_status=Match.RatingCalcStatus.CALCULATED,
    )


def _apply_fan_shadow(match: Match) -> None:
    """Apply shadow FAN rating calculation to both players' hidden_rating.

    For doubles: delta is applied to both members of each team.
    Bye players are skipped.
    """
    from apps.users.rating_utils import rating_to_ntrp_level

    from .rating import (
        MatchScore,
        PlayerRatingSnapshot,
        calculate_new_ratings,
    )

    is_doubles_sparring = bool(match.partner1_id and match.partner2_id)
    is_doubles = bool(match.team1_id and match.team2_id) or is_doubles_sparring

    logger.debug("_apply_fan_shadow: match %s, is_doubles=%s", match.pk, is_doubles)

    # Для парных матчей используем первого игрока команды (или стороны) для расчёта рейтинга
    if is_doubles_sparring:
        p1 = match.player1
        p2 = match.player2
        if not p1 or not p2 or not match.partner1 or not match.partner2:
            logger.warning(
                "_apply_fan_shadow: match %s doubles sparring has missing players",
                match.pk,
            )
            return
        logger.debug("_apply_fan_shadow: doubles sparring, p1=%s, p2=%s", p1.pk, p2.pk)
    elif is_doubles:
        # Парные матчи турнира (team1/team2)
        team1 = match.team1
        team2 = match.team2
        if not team1 or not team2:
            logger.warning(
                "_apply_fan_shadow: match %s has teams but team1=%s, team2=%s",
                match.pk,
                team1,
                team2,
            )
            return
        p1 = team1.player1
        p2 = team2.player1
        if not p1 or not p2:
            logger.warning(
                "_apply_fan_shadow: match %s has teams but p1=%s, p2=%s",
                match.pk,
                p1,
                p2,
            )
            return
        logger.debug("_apply_fan_shadow: doubles match, p1=%s, p2=%s", p1.pk, p2.pk)
    else:
        # Для одиночных матчей используем player1 и player2
        p1 = match.player1
        p2 = match.player2
        if not p1 or not p2:
            logger.warning(
                "_apply_fan_shadow: match %s has no players: p1=%s, p2=%s",
                match.pk,
                p1,
                p2,
            )
            return
        logger.debug("_apply_fan_shadow: singles match, p1=%s, p2=%s", p1.pk, p2.pk)

    if getattr(p1, "is_bye", False) or getattr(p2, "is_bye", False):
        logger.debug("_apply_fan_shadow: match %s has bye players, skipping", match.pk)
        return

    if match.is_no_show_walkover():
        logger.info(
            "_apply_fan_shadow: match %s no-show walkover, фиксированный штраф",
            match.pk,
        )
        _apply_no_show_walkover_rating(match)
        return

    from apps.users.sport_rating import (
        commit_rating,
        hidden_rating_points,
        matches_played_for,
        rating_points,
    )

    sport = match.sport
    # K-factor определяется по количеству матчей ДО этого матча
    # (matches_played уже обновлён выше, поэтому вычитаем 1)
    matches_before_a = max(0, matches_played_for(p1, sport) - 1)
    matches_before_b = max(0, matches_played_for(p2, sport) - 1)

    rating_a = hidden_rating_points(p1, sport)
    rating_b = hidden_rating_points(p2, sport)
    points_a = rating_points(p1, sport)
    points_b = rating_points(p2, sport)

    if matches_before_a == 0 and abs(rating_a - points_a) > 200:
        rating_a = points_a
        logger.warning(
            "Player %s: скрытый рейтинг (%.1f) не соответствует FAN (%.1f) для первого матча. "
            "Используем FAN как начальный рейтинг.",
            p1.pk,
            hidden_rating_points(p1, sport),
            points_a,
        )

    if matches_before_b == 0 and abs(rating_b - points_b) > 200:
        rating_b = points_b
        logger.warning(
            "Player %s: скрытый рейтинг (%.1f) не соответствует FAN (%.1f) для первого матча. "
            "Используем FAN как начальный рейтинг.",
            p2.pk,
            hidden_rating_points(p2, sport),
            points_b,
        )

    snap_a = PlayerRatingSnapshot(rating=rating_a, total_matches=matches_before_a)
    snap_b = PlayerRatingSnapshot(rating=rating_b, total_matches=matches_before_b)

    score_a = MatchScore(
        set1=match.player1_set1 or 0,
        set2=match.player1_set2 or 0,
        set3=match.player1_set3 or 0,
    )
    score_b = MatchScore(
        set1=match.player2_set1 or 0,
        set2=match.player2_set2 or 0,
        set3=match.player2_set3 or 0,
    )

    if is_doubles_sparring:
        a_won = match.winner_id in (match.player1_id, match.partner1_id)
    else:
        a_won = (
            match.winner_team_id == match.team1_id
            if match.team1_id and match.team2_id and match.winner_team_id
            else match.winner_id == p1.pk
        )

    result = calculate_new_ratings(snap_a, snap_b, score_a, score_b, a_won)
    logger.debug(
        "_apply_fan_shadow: calculated ratings p1 %.1f (delta %.1f), p2 %.1f (delta %.1f)",
        result.new_rating_a,
        result.delta_a,
        result.new_rating_b,
        result.delta_b,
    )

    # is_doubles уже определен выше

    # Проверяем, является ли это техническим поражением (Retired)
    is_walkover_loss = match.is_walkover_loss()

    # Определяем проигравшего для применения штрафа
    if is_doubles_sparring:
        loser_team = None
        loser = None
        side_a_players = (match.player1, match.partner1)
        side_b_players = (match.player2, match.partner2)
        loser_side_players = side_b_players if a_won else side_a_players
    elif is_doubles:
        winner_team = match.winner_team
        if winner_team:
            loser_team = match.team2 if winner_team == match.team1 else match.team1
        else:
            loser_team = match.team2 if a_won else match.team1
        loser = None
        side_a_players = (
            (match.team1.player1 if match.team1 else None),
            (match.team1.player2 if match.team1 else None),
        )
        side_b_players = (
            (match.team2.player1 if match.team2 else None),
            (match.team2.player2 if match.team2 else None),
        )
        loser_side_players = None
    else:
        loser = p2 if a_won else p1
        loser_team = None
        side_a_players = None
        side_b_players = None
        loser_side_players = None

    # Update hidden_rating and total_points for player1 side
    if is_doubles:
        for p in (
            (side_a_players or ())
            if is_doubles_sparring
            else (match.team1.player1, match.team1.player2)
        ):
            if p and not getattr(p, "is_bye", False):
                new_rating = result.new_rating_a
                # Применяем штраф -40 очков для проигравшего при тех. поражении
                if is_walkover_loss and (
                    (loser_team and p in (loser_team.player1, loser_team.player2))
                    or (loser_side_players and p in loser_side_players)
                ):
                    new_rating = max(0, new_rating - 40.0)
                    logger.info(
                        "Player %s: штраф -40 очков за тех. поражение (Retired)", p.pk
                    )
                old_rating = rating_points(p, sport)
                old_ntrp = rating_to_ntrp_level(old_rating)
                commit_rating(p, new_rating, sport)
                new_ntrp = rating_to_ntrp_level(new_rating)
                logger.debug(
                    "Player %s (doubles team1): rating updated %.1f -> %.1f (delta: %.1f), Сила %s -> %s",
                    p.pk,
                    old_rating,
                    new_rating,
                    new_rating - old_rating,
                    old_ntrp,
                    new_ntrp,
                )
                # Критическое событие: изменение рейтинга игрока
                if abs(new_rating - old_rating) > 50:
                    logger.warning(
                        "CRITICAL: Large rating change for player %s: %.1f -> %.1f (delta: %.1f)",
                        p.pk,
                        old_rating,
                        new_rating,
                        new_rating - old_rating,
                    )
    else:
        new_rating_a = result.new_rating_a
        # Применяем штраф -40 очков для проигравшего при тех. поражении
        if is_walkover_loss and loser == p1:
            new_rating_a = max(0, new_rating_a - 40.0)
            logger.info("Player %s: штраф -40 очков за тех. поражение (Retired)", p1.pk)
        old_rating_p1 = rating_points(p1, sport)
        old_ntrp_p1 = rating_to_ntrp_level(old_rating_p1)
        commit_rating(p1, new_rating_a, sport)
        new_ntrp_p1 = rating_to_ntrp_level(new_rating_a)
        logger.debug(
            "Player %s (singles): rating updated %.1f -> %.1f (delta: %.1f), Сила %s -> %s",
            p1.pk,
            old_rating_p1,
            new_rating_a,
            new_rating_a - old_rating_p1,
            old_ntrp_p1,
            new_ntrp_p1,
        )
        # Критическое событие: изменение рейтинга игрока
        if abs(new_rating_a - old_rating_p1) > 50:
            logger.warning(
                "CRITICAL: Large rating change for player %s: %.1f -> %.1f (delta: %.1f)",
                p1.pk,
                old_rating_p1,
                new_rating_a,
                new_rating_a - old_rating_p1,
            )

    # Update hidden_rating and total_points for player2 side
    if is_doubles:
        for p in (
            (side_b_players or ())
            if is_doubles_sparring
            else (match.team2.player1, match.team2.player2)
        ):
            if p and not getattr(p, "is_bye", False):
                new_rating = result.new_rating_b
                # Применяем штраф -40 очков для проигравшего при тех. поражении
                if is_walkover_loss and (
                    (loser_team and p in (loser_team.player1, loser_team.player2))
                    or (loser_side_players and p in loser_side_players)
                ):
                    new_rating = max(0, new_rating - 40.0)
                    logger.info(
                        "Player %s: штраф -40 очков за тех. поражение (Retired)", p.pk
                    )
                old_rating = rating_points(p, sport)
                old_ntrp = rating_to_ntrp_level(old_rating)
                commit_rating(p, new_rating, sport)
                new_ntrp = rating_to_ntrp_level(new_rating)
                logger.debug(
                    "Player %s (doubles team2): rating updated %.1f -> %.1f (delta: %.1f), Сила %s -> %s",
                    p.pk,
                    old_rating,
                    new_rating,
                    new_rating - old_rating,
                    old_ntrp,
                    new_ntrp,
                )
                # Критическое событие: изменение рейтинга игрока
                if abs(new_rating - old_rating) > 50:
                    logger.warning(
                        "CRITICAL: Large rating change for player %s: %.1f -> %.1f (delta: %.1f)",
                        p.pk,
                        old_rating,
                        new_rating,
                        new_rating - old_rating,
                    )
    else:
        new_rating_b = result.new_rating_b
        # Применяем штраф -40 очков для проигравшего при тех. поражении
        if is_walkover_loss and loser == p2:
            new_rating_b = max(0, new_rating_b - 40.0)
            logger.info("Player %s: штраф -40 очков за тех. поражение (Retired)", p2.pk)
        old_rating_p2 = rating_points(p2, sport)
        old_ntrp_p2 = rating_to_ntrp_level(old_rating_p2)
        commit_rating(p2, new_rating_b, sport)
        new_ntrp_p2 = rating_to_ntrp_level(new_rating_b)
        logger.debug(
            "Player %s (singles): rating updated %.1f -> %.1f (delta: %.1f), Сила %s -> %s",
            p2.pk,
            old_rating_p2,
            new_rating_b,
            new_rating_b - old_rating_p2,
            old_ntrp_p2,
            new_ntrp_p2,
        )
        # Критическое событие: изменение рейтинга игрока
        if abs(new_rating_b - old_rating_p2) > 50:
            logger.warning(
                "CRITICAL: Large rating change for player %s: %.1f -> %.1f (delta: %.1f)",
                p2.pk,
                old_rating_p2,
                new_rating_b,
                new_rating_b - old_rating_p2,
            )

    # Store deltas and mark as calculated
    Match.objects.filter(pk=match.pk).update(
        rating_delta_player1=result.delta_a,
        rating_delta_player2=result.delta_b,
        rating_status=Match.RatingCalcStatus.CALCULATED,
    )


@receiver(post_save, sender=MatchResultProposal)
def apply_proposal_on_admin_accept(sender, instance, created, **kwargs):
    """
    Когда админ вручную меняет статус заявки на «Подтверждено» — применить результат к матчу.
    При подтверждении через ЛК (confirm_proposal) apply_proposal вызывается из view,
    матч уже обновлён, поэтому пропускаем (match.status in COMPLETED/WALKOVER).
    """
    if (
        instance.status != Match.ProposalStatus.ACCEPTED
        or instance.applied_at is not None
    ):
        return
    match = instance.match
    if match.status in (Match.MatchStatus.COMPLETED, Match.MatchStatus.WALKOVER):
        return  # уже применено (например, из confirm_proposal)
    apply_proposal(instance)


@receiver(m2m_changed, sender=Tournament.participants.through)
def on_tournament_participants_changed(
    sender, instance, action, reverse=False, pk_set=None, **kwargs: Any
) -> None:
    """После добавления участников — статус CRM «Участвует» и «Старт после набора»."""
    if action != "post_add":
        return

    try:
        from apps.tournaments.crm_service import mark_players_participating

        if reverse and pk_set:
            for tournament in Tournament.objects.filter(pk__in=pk_set):
                mark_players_participating(tournament, {instance.pk})
        elif not reverse and pk_set:
            mark_players_participating(instance, set(pk_set))
    except Exception:
        logger.exception(
            "CRM mark_players_participating failed for instance pk=%s",
            getattr(instance, "pk", None),
        )

    if reverse:
        return

    try:
        from apps.tournaments.start_after_fill import maybe_progress_start_after_fill

        maybe_progress_start_after_fill(instance)
    except Exception:
        logger.exception(
            "start_after_fill progress failed for tournament pk=%s",
            getattr(instance, "pk", None),
        )


@receiver(post_save, sender=TournamentTeam)
def on_tournament_team_saved(sender, instance, **kwargs: Any) -> None:
    """После сохранения команды — статус CRM «Участвует» и «Старт после набора»."""
    tournament = getattr(instance, "tournament", None)
    if tournament is None:
        return
    try:
        from apps.tournaments.crm_service import mark_players_participating

        team_player_ids = {
            pid
            for pid in (
                getattr(instance, "player1_id", None),
                getattr(instance, "player2_id", None),
            )
            if pid
        }
        if team_player_ids:
            mark_players_participating(tournament, team_player_ids)
    except Exception:
        logger.exception(
            "CRM mark_players_participating failed for doubles tournament pk=%s",
            getattr(tournament, "pk", None),
        )

    if getattr(instance, "player2_id", None) is None:
        return
    try:
        from apps.tournaments.start_after_fill import maybe_progress_start_after_fill

        maybe_progress_start_after_fill(tournament)
    except Exception:
        logger.exception(
            "start_after_fill progress failed for doubles tournament pk=%s",
            getattr(tournament, "pk", None),
        )
