"""Контекст положения о турнире, общий для PDF и Word.

Тексты разделов собираются из полей турнира и коротких правил формата,
чтобы PDF и DOCX не расходились.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from django.utils import timezone

from apps.core.geo import normalize_geo_text
from apps.tournaments.models import Tournament, TournamentFormat
from apps.users.skill_levels import skill_with_ntrp

SECTION_GENERAL = "Общие положения"
SECTION_SCHEDULE = "Сроки и место проведения"
SECTION_PARTICIPANTS = "Участники"
SECTION_FEE = "Регистрация и взнос"
SECTION_SYSTEM = "Система проведения"
SECTION_MATCH_RESULT = "Завершение матча и фиксация результата"
SECTION_WALKOVER = "Неявки и сроки матчей"
SECTION_POINTS = "Система начисления очков"
SECTION_EXTRA = "Дополнительные положения"

_MATCH_FORMAT_TEXT: dict[str, str] = {
    "1_set_6": "1 сет до 6 геймов. При счёте 6:6 сет играется до 7.",
    "1_set_tiebreak": "1 сет до 6 геймов, при 6:6 — тай-брейк до 7 очков.",
    "2_sets": (
        "Матч из двух сетов. Побеждает тот, кто выиграет оба; "
        "при счёте 1:1 играется решающий сет или, по договорённости, тай-брейк."
    ),
    "fast4": "Два коротких сета до 4 геймов, при счёте 1:1 — супертай-брейк до 10 очков.",
}


def _lines(*parts: str) -> tuple[str, ...]:
    """Собрать абзацы правил в кортеж, удобный для mypy."""
    return parts


_FORMAT_RULES: dict[str, tuple[str, ...]] = {
    "single_elimination": _lines(
        "Турнир играется на выбывание: проигравший в основной сетке выбывает, "
        "победитель проходит в следующий раунд.",
        "Участники посеяны по рейтингу, сильнейшие не встречаются в первом круге. "
        "Если число участников не степень двойки, свободные места занимает "
        "служебный участник «Свободный круг»: соперник проходит дальше без игры.",
        "Проигравшие в первом круге играют дополнительную сетку («подвал»), "
        "чтобы при достаточном составе каждый провёл минимум два матча.",
        "Очки рейтинга начисляются в момент вылета: чем дальше прошёл участник, "
        "тем больше очков он получает.",
    ),
    "olympic_consolation": _lines(
        "Турнир играется по олимпийской системе с определением всех мест.",
        "Основная сетка — на выбывание, посев по рейтингу. При нечётном составе "
        "используется «Свободный круг».",
        "Проигравший в раунде основной сетки переходит в утешительную сетку "
        "за соответствующий диапазон мест (3–4, 5–8 и далее). "
        "Итоговое место определяется только сыгранным матчем.",
        "Очки рейтинга начисляются по занятому месту после последнего матча участника.",
    ),
    "round_robin": _lines(
        "Каждый участник играет с каждым ровно один раз.",
        "При нечётном составе в каждом туре один участник свободен от игры.",
        "Победитель определяется по числу побед: 1 очко за победу, 0 за поражение. "
        "При равенстве учитываются личная встреча, затем разница сетов и геймов.",
    ),
    "weekend_day": _lines(
        "Турнир проходит в два этапа: групповой и плей-офф.",
        "Участники распределяются змейкой по рейтингу в 2–6 групп. "
        "В группе каждый играет с каждым.",
        "В основную сетку плей-офф выходят занявшие 1-е и 2-е места. "
        "Пары первого раунда составляются так, чтобы участники одной группы "
        "не встретились сразу. Занявшие 3-е места играют утешительную сетку.",
        "Очки рейтинга начисляются по итоговому месту.",
    ),
}


@dataclass(frozen=True)
class InfoRow:
    """Строка таблицы «параметр — значение»."""

    label: str
    value: str


@dataclass(frozen=True)
class Section:
    """Раздел положения."""

    title: str
    paragraphs: tuple[str, ...] = ()
    rows: tuple[InfoRow, ...] = ()
    bullets: tuple[str, ...] = ()


@dataclass(frozen=True)
class RegulationContext:
    """Готовое положение о турнире."""

    tournament_name: str
    sport_label: str
    format_label: str
    variant_label: str
    organizer_name: str
    generated_on: str
    public_url: str
    sections: tuple[Section, ...]
    platform_name: str = "TennisFan"


def build_regulation_context(
    tournament: Tournament,
    *,
    public_url: str = "",
    generated_at: datetime | None = None,
    platform_name: str = "TennisFan",
) -> RegulationContext:
    """Собрать разделы положения из данных турнира.

    Args:
        tournament: Турнир, для которого формируется документ.
        public_url: Абсолютная ссылка на публичную страницу.
        generated_at: Момент формирования. По умолчанию — текущее время.
        platform_name: Бренд сайта, с которого скачивают документ
            (TennisFan или TennisTop).

    Returns:
        RegulationContext: Разделы, общие для PDF и Word.
    """
    moment = generated_at or timezone.localtime()
    if timezone.is_aware(moment):
        moment = timezone.localtime(moment)
    brand = platform_name.strip() or "TennisFan"
    sections = (
        _general_section(tournament, brand),
        _schedule_section(tournament),
        _participants_section(tournament),
        _fee_section(tournament),
        _system_section(tournament),
        _match_result_section(tournament),
        _walkover_section(tournament),
        _points_section(tournament),
        _extra_section(tournament),
    )
    club = tournament.club
    return RegulationContext(
        tournament_name=tournament.name,
        sport_label=tournament.get_sport_display(),
        format_label=tournament.get_format_display(),
        variant_label=tournament.get_variant_display(),
        organizer_name=club.name if club else brand,
        generated_on=moment.strftime("%d.%m.%Y"),
        public_url=public_url,
        sections=tuple(section for section in sections if section is not None),
        platform_name=brand,
    )


def _general_section(tournament: Tournament, platform_name: str) -> Section:
    """Цели, организатор и вид соревнования."""
    club = tournament.club
    if club is None:
        organizer = f"Организатор — платформа {platform_name}."
    else:
        location = _address_with_locality(club.city, club.address)
        contacts = ", ".join(
            part for part in (location, club.phone, club.email) if part
        )
        responsible = (club.admin_name or "").strip()
        if responsible and responsible.casefold() != club.name.casefold():
            organizer = f"Организатор — {club.name}, {responsible}."
        else:
            organizer = f"Организатор — {club.name}."
        if contacts:
            organizer = f"{organizer} Контакты: {contacts}."
    return Section(
        title=SECTION_GENERAL,
        paragraphs=(
            "Положение определяет порядок проведения турнира, условия допуска, "
            "систему розыгрыша и начисление рейтинговых очков "
            f"на платформе {platform_name}.",
            organizer,
        ),
        rows=(
            InfoRow("Вид спорта", tournament.get_sport_display()),
            InfoRow("Тип турнира", tournament.get_tournament_type_display()),
            InfoRow("Статус", tournament.get_status_display()),
        ),
    )


def _schedule_section(tournament: Tournament) -> Section:
    """Сроки, город и площадка."""
    duration = (
        "Однодневный" if tournament.is_one_day else tournament.get_duration_display()
    )
    days = tournament.match_days_per_round or 7
    rows = [
        InfoRow("Сроки", _dates_label(tournament)),
        InfoRow("Формат по длительности", duration),
    ]
    if not tournament.is_one_day:
        rows.append(InfoRow("Дней на раунд", str(days)))
    rows.extend(
        [
            InfoRow("Место", _place_label(tournament)),
        ]
    )
    court = tournament.court
    if court is not None and not tournament.venue_is_pending:
        venue_address = court.display_address
        if venue_address:
            rows.append(InfoRow("Адрес площадки", venue_address))
        surface = (court.surface or "").strip()
        if surface:
            rows.append(InfoRow("Покрытие", surface))
    return Section(title=SECTION_SCHEDULE, rows=tuple(rows))


def _participants_section(tournament: Tournament) -> Section:
    """Допуск: категории, пол, численность."""
    categories = [
        skill_with_ntrp(item.category) for item in tournament.allowed_categories.all()
    ]
    if tournament.is_doubles():
        limit_rows = (
            InfoRow("Минимум команд", _optional_count(tournament.min_teams)),
            InfoRow("Максимум команд", _optional_count(tournament.max_teams)),
            InfoRow("Зарегистрировано команд", str(tournament.full_teams_count())),
        )
    else:
        registered = tournament.participants.filter(is_bye=False).count()
        limit_rows = (
            InfoRow("Минимум участников", _optional_count(tournament.min_participants)),
            InfoRow(
                "Максимум участников", _optional_count(tournament.max_participants)
            ),
            InfoRow("Зарегистрировано", str(registered)),
        )
    return Section(
        title=SECTION_PARTICIPANTS,
        rows=(
            InfoRow("Категории", ", ".join(categories) if categories else "Не указаны"),
            InfoRow("Пол", tournament.get_gender_display()),
            InfoRow("Разряд", tournament.get_variant_display()),
            *limit_rows,
        ),
    )


def _fee_section(tournament: Tournament) -> Section:
    """Взнос, постоплата и что не входит в стоимость."""
    rows = [InfoRow("Вступительный взнос", _money(tournament.entry_fee))]
    paragraphs: list[str] = []
    if tournament.allow_postpayment:
        hours = _hours_label(tournament.get_postpayment_deadline_hours())
        rows.append(
            InfoRow(
                "Постоплата",
                (
                    "Регистрация проходит без предоплаты. После её закрытия "
                    "участникам, не оплатившим взнос, будет направлена ссылка "
                    f"на оплату. Взнос необходимо внести в течение {hours}, "
                    "или участие в турнире аннулируется."
                ),
            )
        )
    else:
        rows.append(InfoRow("Постоплата", "Не предусмотрена."))
    if tournament.allow_onsite_payment:
        rows.append(
            InfoRow(
                "Оплата на корте",
                (
                    "Разрешена: участник может передать взнос организатору "
                    "на площадке."
                ),
            )
        )
    else:
        rows.append(InfoRow("Оплата на корте", "Не предусмотрена."))
    if tournament.start_after_fill:
        deadline = "Не задан: турнир запускается по набору состава."
    elif tournament.registration_deadline:
        deadline = timezone.localtime(tournament.registration_deadline).strftime(
            "%d.%m.%Y %H:%M"
        )
    else:
        deadline = "Не указан"
    rows.append(InfoRow("Дедлайн регистрации", deadline))
    if not tournament.is_one_day:
        paragraphs.append(
            "Вступительный взнос не включает оплату корта: "
            "корт на матчи участники оплачивают отдельно."
        )
    paragraphs.append(
        "Регистрация открыта на публичной странице турнира до дедлайна "
        "или до заполнения максимального состава."
    )
    return Section(title=SECTION_FEE, rows=tuple(rows), paragraphs=tuple(paragraphs))


def _system_section(tournament: Tournament) -> Section:
    """Формат сетки и формат матча."""
    rules = _FORMAT_RULES.get(
        str(tournament.format),
        _lines("Порядок розыгрыша определяется организатором."),
    )
    from apps.tournaments.manual_stages import CUSTOM_KINDS, has_manual_stages

    if (
        tournament.uses_manual_pairing()
        and not tournament.manual_stages.exclude(kind__in=CUSTOM_KINDS).exists()
    ):
        rules = _lines(
            "Организатор выбирает туры, формат каждой сетки и состав участников.",
            "В одном туре могут одновременно проходить несколько сеток с разными участниками.",
            "Организатор определяет, какие сетки разыгрывают итоговые места. Сезонные очки начисляются после публикации общего зачёта.",
        )
    elif has_manual_stages(tournament):
        rules = _lines(
            "Организатор вручную распределяет участников в круговые отборы; в каждом все играют со всеми.",
            "После завершения отбора организатор определяет состав и посев основной и утешительной олимпийских сеток.",
            "В каждой олимпийской сетке первое поражение прекращает участие. Победители проходят по дереву сетки.",
            "При неполной сетке первые позиции посева проходят без игры. Итоги подводятся после обоих финалов.",
            "Места утешительной сетки следуют за местами основной; выбывшие в одном круге делят место.",
            "Сезонные очки за итоговое место начисляются один раз после завершения обеих сеток.",
        )
    rows = [
        InfoRow(
            "Система",
            (
                "Ручной формат"
                if tournament.uses_manual_pairing()
                else tournament.get_format_display()
            ),
        ),
        InfoRow("Вариант", tournament.get_variant_display()),
    ]
    match_format = (tournament.match_format or "").strip()
    if match_format:
        rows.append(InfoRow("Формат матча", tournament.get_match_format_display()))
        extra = _MATCH_FORMAT_TEXT.get(match_format)
        if extra:
            rules = (*rules, extra)
    return Section(title=SECTION_SYSTEM, rows=tuple(rows), paragraphs=rules)


def _match_result_section(tournament: Tournament) -> Section | None:
    """Договорённости о третьем сете и нестандартном результате.

    Раздел добавляется только для сеток, где места не определяются
    полным результатом каждого матча: круговые и однодневные турниры
    оставляют без изменений.
    """
    if not tournament.allows_nonstandard_result():
        return None
    return Section(
        title=SECTION_MATCH_RESULT,
        paragraphs=(
            "До начала матча стороны договариваются, как завершать игру при "
            "счёте 1:1 по сетам. Выбранный вариант действует до конца матча.",
            "Результат вносят на странице матча на сайте: укажите геймы обеих "
            "сторон в каждом сете и выберите победителя в поле «Кто победил?». "
            "Если матч остановлен по времени, отметьте «Нестандартный результат "
            "по договорённости» — победитель берётся из выбранного поля, а не "
            "из незавершённого счёта. Счёт 0:0 не принимается; если игра не "
            "состоялась, оформляется неявка.",
            "Предложенный результат применяется сразу после внесения. Если "
            "вторая сторона не подтвердит его, предложение автоматически "
            "считается принятым. В финале и матче за 3-е место сокращённые "
            "форматы не применяются.",
        ),
        bullets=(
            "полный третий сет до 6 геймов, при 6:6 — тай-брейк до 7 очков;",
            "вместо третьего сета — супертай-брейк до 10 очков;",
            "вместо третьего сета — тай-брейк до 7 очков по договорённости;",
            "остановка по времени с фиксацией фактического счёта, например "
            "6:1 3:1, как нестандартного результата.",
        ),
    )


def _walkover_section(tournament: Tournament) -> Section:
    """Дедлайны раундов и техническое поражение."""
    if tournament.is_one_day:
        intro = (
            "Матчи однодневного турнира играются в день старта. "
            "Дедлайны и техническое поражение — по решению организатора."
        )
    else:
        days = tournament.match_days_per_round or 7
        intro = (
            f"На проведение матчей раунда (тура) отводится {days} дн. "
            "с даты старта раунда. Матч нужно сыграть до дедлайна."
        )
    return Section(
        title=SECTION_WALKOVER,
        paragraphs=(
            intro,
            "Если матч не сыгран в срок, организатор вправе зафиксировать "
            "техническое поражение неявившейся стороне. При неявке обеих сторон "
            "результат фиксируется как обоюдная неявка.",
            "Перенос дедлайна возможен только решением организатора.",
        ),
    )


def _points_section(tournament: Tournament) -> Section:
    """Таблица рейтинговых очков по формату турнира."""
    if tournament.format == TournamentFormat.SINGLE_ELIMINATION:
        rows = (
            InfoRow("Вылет в 1 круге", str(tournament.fan_points_r1)),
            InfoRow("Вылет во 2 круге", str(tournament.fan_points_r2)),
            InfoRow("Вылет в полуфинале", str(tournament.fan_points_sf)),
            InfoRow("Финалист", str(tournament.fan_points_final)),
            InfoRow("Победитель", str(tournament.fan_points_winner)),
        )
        note = "Очки начисляются за этап, на котором участник завершил турнир."
    else:
        rows = (
            InfoRow("1 место", str(tournament.fan_points_winner)),
            InfoRow("2 место", str(tournament.fan_points_final)),
            InfoRow("3–4 места", str(tournament.fan_points_sf)),
            InfoRow("5–8 места", str(tournament.fan_points_r2)),
            InfoRow("9 место и ниже", str(tournament.fan_points_r1)),
        )
        note = "Очки начисляются по итоговому месту."
        if tournament.format == TournamentFormat.ROUND_ROBIN:
            note = (
                "Очки рейтинга начисляются по итоговому месту. "
                "Это отдельно от очков за победы внутри турнира."
            )
    return Section(title=SECTION_POINTS, rows=rows, paragraphs=(note,))


def _extra_section(tournament: Tournament) -> Section | None:
    """Текст организатора, если он заполнен."""
    text = (tournament.regulation_extra or "").strip()
    if not text:
        return None
    paragraphs = tuple(part.strip() for part in text.splitlines() if part.strip())
    return Section(title=SECTION_EXTRA, paragraphs=paragraphs)


def _address_with_locality(locality: str, address: str) -> str:
    """Адрес с населённым пунктом, если его ещё нет в строке.

    Args:
        locality: Город или посёлок.
        address: Улица и дом, иногда уже с городом.

    Returns:
        Одна строка. Пустая, если оба поля пустые.
    """
    place = " ".join((locality or "").split())
    street = " ".join((address or "").split())
    if not place:
        return street
    if not street:
        return place
    place_key = normalize_geo_text(place)
    already_there = any(
        normalize_geo_text(part) == place_key
        for part in street.split(",")
        if part.strip()
    )
    if already_there:
        return street
    return f"{place}, {street}"


def _hours_label(hours: int) -> str:
    """Срок в часах с правильным склонением: «1 час», «24 часа», «12 часов»."""
    count = abs(int(hours))
    mod100 = count % 100
    mod10 = count % 10
    if 11 <= mod100 <= 14:
        word = "часов"
    elif mod10 == 1:
        word = "час"
    elif 2 <= mod10 <= 4:
        word = "часа"
    else:
        word = "часов"
    return f"{count} {word}"


def _dates_label(tournament: Tournament) -> str:
    """Сроки: явные даты или запуск по набору."""
    time_label = (
        f", начало в {tournament.start_time.strftime('%H:%M')}"
        if tournament.start_time is not None
        else ""
    )
    if tournament.start_date_is_pending:
        return f"Старт после набора состава{time_label}"
    if tournament.start_after_fill and tournament.start_date is None:
        return f"Старт после набора состава{time_label}"
    start = _fmt_date(tournament.start_date)
    end = _fmt_date(tournament.end_date)
    if start and end and tournament.start_date != tournament.end_date:
        return f"{start} — {end}{time_label}"
    return f"{start or 'Не указаны'}{time_label}"


def _place_label(tournament: Tournament) -> str:
    """Город, район и корт одной строкой."""
    if tournament.venue_is_pending:
        locality = _locality(tournament)
        if locality:
            return f"{locality}. Площадка будет объявлена после набора."
        return "Площадка будет объявлена после набора."
    parts = [_locality(tournament)]
    court = tournament.court
    if court is not None:
        parts.append(court.name)
    text = ", ".join(part for part in parts if part)
    return text or "Не указано"


def _locality(tournament: Tournament) -> str:
    """Район или город и регион без повторов."""
    parts: list[str] = []
    if tournament.geo_area_id and tournament.geo_area is not None:
        parts.append(tournament.geo_area.name)
    if tournament.region:
        region = tournament.get_region_display()
        if region and region not in parts:
            parts.append(region)
    city = (tournament.city or "").strip()
    if city and city not in " ".join(parts):
        parts.append(city)
    return ", ".join(parts)


def _fmt_date(value: date | datetime | None) -> str:
    """Дата в виде ДД.ММ.ГГГГ или пустая строка."""
    if value is None:
        return ""
    return value.strftime("%d.%m.%Y")


def _optional_count(value: int | None) -> str:
    """Число или пометка, что лимит не задан."""
    if value is None:
        return "Не ограничен"
    return str(value)


def _money(value: Decimal | int | float | None) -> str:
    """Сумма взноса: «бесплатно» или рубли без лишних копеек."""
    if value is None:
        return "Бесплатно"
    amount = Decimal(value)
    if amount <= 0:
        return "Бесплатно"
    text = f"{amount:.2f}".replace(".", ",")
    if text.endswith(",00"):
        text = text[:-3]
    return f"{text} ₽"
