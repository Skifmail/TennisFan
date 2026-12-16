"""Утилиты определения фотографий с победителями и награждением."""

from __future__ import annotations

import re

_WINNER_EMOJI_RE = re.compile(r"[\U0001f3c6\U0001f947\U0001f948\U0001f949\U0001f396]")

_WINNER_TEXT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bпобедител[ьяюейямьницвыамих]*\b"),
    re.compile(r"\bчемпион[каыовеуамх]*\b"),
    re.compile(r"\bпризер[каыовеуамх]*\b"),
    re.compile(r"\bнагражден[иеяюийямиях]*\b"),
    re.compile(r"\bмедал[ьияейямияхстквыоаму]*\b"),
    re.compile(r"\bпьедестал[ауеом]*\b"),
    re.compile(r"\bс\s+победой\b"),
    re.compile(r"\b(?:вручение|обладател[ьи])\s+кубк[аов]\b"),
    re.compile(r"\bс\s+кубк(?:ом|ами)\b"),
    re.compile(r"\b[123]\s*(?:[-–]?\s*[емугояй]+\s+)?мест(?:о|а|у|е|ом)\b"),
    re.compile(r"\b(?:перв|втор|треть)(?:ое|ым|ого|ому|ом)\s+мест(?:о|а|у|е|ом)\b"),
)


def caption_indicates_winner(caption: str | None) -> bool:
    """Проверить, указывает ли подпись к фото на победителей или награждение.

    Распознаёт эмодзи кубков/медалей и характерные формулировки («победители»,
    «1 место», «с первым местом», «чемпион», «призёр», «награждение», «медаль»),
    избегая ложных срабатываний на названия турниров со словом «Кубок».

    Args:
        caption: Текст подписи к фотографии или ``None``.

    Returns:
        bool: ``True``, если подпись явно относится к победителям/награждению.
    """
    if not caption:
        return False
    raw = caption.strip()
    if not raw:
        return False
    if _WINNER_EMOJI_RE.search(raw):
        return True
    normalized = raw.lower().replace("ё", "е")
    return any(pattern.search(normalized) for pattern in _WINNER_TEXT_PATTERNS)
