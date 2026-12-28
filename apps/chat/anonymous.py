"""Стабильные анонимные обозначения участников городского чата."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from django.utils.crypto import salted_hmac

PARTICIPANT_SALT: Final = "chat.participant.v1"
# Шесть байт помещаются в точный целочисленный диапазон JavaScript.
PARTICIPANT_ID_BYTES: Final = 6
LABEL_MIN: Final = 100_000
LABEL_SPAN: Final = 900_000

ANONYMOUS_EMOJIS: Final[tuple[str, ...]] = (
    "🦊",
    "🐻",
    "🐼",
    "🐨",
    "🐯",
    "🦁",
    "🐮",
    "🐷",
    "🐸",
    "🐵",
    "🐔",
    "🐧",
    "🐦",
    "🦆",
    "🦅",
    "🦉",
    "🦇",
    "🐺",
    "🐗",
    "🐴",
    "🦄",
    "🐝",
    "🦋",
    "🐌",
    "🐞",
    "🐜",
    "🕷️",
    "🦂",
    "🐢",
    "🐍",
    "🦎",
    "🦖",
    "🦕",
    "🐙",
    "🦑",
    "🦐",
    "🦞",
    "🦀",
    "🐡",
    "🐠",
    "🐟",
    "🐬",
    "🐳",
    "🐋",
    "🦈",
    "🦭",
    "🐊",
    "🐅",
    "🐆",
    "🦓",
    "🦍",
    "🦧",
    "🦣",
    "🐘",
    "🦛",
    "🦏",
    "🐪",
    "🐫",
    "🦒",
    "🦘",
    "🦬",
    "🐃",
    "🐂",
    "🐄",
    "🐎",
    "🐖",
    "🐏",
    "🐑",
    "🦙",
    "🐐",
    "🦌",
    "🐕",
    "🐩",
    "🦮",
    "🐈",
    "🪶",
    "🐓",
    "🦃",
    "🦤",
    "🦚",
    "🦜",
    "🦢",
    "🦩",
    "🕊️",
    "🐇",
    "🦝",
    "🦨",
    "🦡",
    "🦫",
    "🦦",
    "🦥",
    "🐁",
    "🐀",
    "🐿️",
    "🦔",
    "🐉",
    "🐲",
    "🌵",
    "🎄",
    "🌲",
    "🌳",
    "🌴",
    "🌱",
    "🌿",
    "☘️",
    "🍀",
    "🎍",
    "🪴",
    "🍃",
    "🍂",
    "🍁",
    "🍄",
    "🐚",
    "🪨",
    "🌾",
    "💐",
    "🌷",
    "🌹",
    "🥀",
    "🌺",
    "🌻",
    "🌼",
    "🌸",
    "🌞",
    "🌝",
    "🌚",
    "🌙",
    "⭐",
    "🌟",
    "✨",
    "⚡",
    "🔥",
    "🌈",
    "☀️",
    "⛅",
    "☁️",
    "🌊",
    "💧",
    "💦",
    "☔",
)
FALLBACK_EMOJI: Final = "🙂"


def participant_id(*, room_id: int, user_id: int) -> int:
    """Вычисляет обозначение участника, действующее только в одной комнате.

    Без секретного ключа по нему нельзя узнать аккаунт или связать участие
    одного человека в разных чатах.

    Args:
        room_id: Комната показа.
        user_id: Номер аккаунта, который нельзя передавать в браузер.

    Returns:
        Постоянное положительное число для этой комнаты.
    """
    digest = salted_hmac(
        PARTICIPANT_SALT, f"{room_id}:{user_id}", algorithm="sha256"
    ).digest()
    return int.from_bytes(digest[:PARTICIPANT_ID_BYTES], "big") + 1


def participant_label(*, room_id: int, user_id: int) -> str:
    """Возвращает короткую подпись участника, скрывшего имя.

    Args:
        room_id: Комната показа.
        user_id: Номер аккаунта.

    Returns:
        Подпись вида «Участник #482913».
    """
    number = participant_id(room_id=room_id, user_id=user_id) % LABEL_SPAN
    return f"Участник #{LABEL_MIN + number}"


def anonymous_emoji_map(*, room_id: int, user_ids: Iterable[int]) -> dict[int, str]:
    """Назначает участникам разные эмодзи, не меняя их при повторном открытии.

    Эмодзи зависит от обозначения участника в этой комнате. Если два
    предпочтения совпадают, свободный значок выбирается детерминированно
    по возрастанию обозначений. Поэтому один и тот же пользователь
    получает одинаковый значок при повторных запросах списка.

    Args:
        room_id: Комната, в рамках которой нужны различимые обозначения.
        user_ids: Идентификаторы участников, включая скрытых.

    Returns:
        Соответствие идентификатора пользователя и выбранного эмодзи.
    """
    public_ids = {
        user_id: participant_id(room_id=room_id, user_id=user_id)
        for user_id in user_ids
    }
    result: dict[int, str] = {}
    taken: set[int] = set()
    for user_id, public_id in sorted(public_ids.items(), key=lambda item: item[1]):
        if len(taken) >= len(ANONYMOUS_EMOJIS):
            result[user_id] = FALLBACK_EMOJI
            continue
        index = public_id % len(ANONYMOUS_EMOJIS)
        while index in taken:
            index = (index + 1) % len(ANONYMOUS_EMOJIS)
        taken.add(index)
        result[user_id] = ANONYMOUS_EMOJIS[index]
    return result
