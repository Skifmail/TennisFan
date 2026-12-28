"""Безопасный разбор денежных сумм, пришедших от пользователя."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

MAX_DONATION_AMOUNT = Decimal("1000000")


def parse_donation_amount(raw: str | None) -> Decimal | None:
    """Разобрать сумму доната и проверить её границы до форматирования.

    Число вида ``1e1000000000`` при выводе разворачивается в миллиард цифр,
    поэтому недопустимые значения отсекаются сразу после разбора.

    Args:
        raw (str | None): Сумма из запроса; допускается десятичная запятая.

    Returns:
        Decimal | None: Сумма, округлённая до копеек, либо ``None``, если она
        нечисловая, меньше копейки или больше ``MAX_DONATION_AMOUNT``.
    """
    try:
        amount = Decimal((raw or "").strip().replace(",", "."))
    except InvalidOperation:
        return None
    if not amount.is_finite() or not 0 < amount <= MAX_DONATION_AMOUNT:
        return None
    rounded = amount.quantize(Decimal("0.01"))
    return rounded if rounded > 0 else None
