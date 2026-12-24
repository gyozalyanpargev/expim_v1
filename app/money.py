from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

MONEY_QUANT = Decimal("0.01")
PERCENT_QUANT = Decimal("0.01")
HUNDRED = Decimal("100")
MAX_MONEY = Decimal("999999999.99")
MIN_MONEY = Decimal("0.00")


def parse_decimal(value: Any, *, field_name: str = "value") -> Decimal:
    """Strictly parse a finite Decimal without floating-point drift."""
    if isinstance(value, bool):
        raise ValueError(f"Поле «{field_name}» не может быть логическим значением.")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        # Convert via str() so decimal literal representation is preserved;
        # NaN/Infinity are rejected immediately below.
        dec = Decimal(str(value))
    elif isinstance(value, str):
        cleaned = value.strip().replace("\u00a0", "").replace(" ", "").replace(",", ".")
        if not cleaned:
            raise ValueError(f"Поле «{field_name}» не может быть пустым.")
        try:
            dec = Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError(f"Поле «{field_name}» должно быть корректным числом.") from exc
    else:
        raise ValueError(f"Поле «{field_name}» должно быть числом.")

    if not dec.is_finite():
        raise ValueError(f"Поле «{field_name}» не может быть NaN или Infinity.")
    return dec


def round_money(value: Decimal) -> Decimal:
    """Round Decimal monetary value to 2 decimal places using ROUND_HALF_UP."""
    return value.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def validate_non_negative_money(value: Any, *, field_name: str = "сумма") -> Decimal:
    """Parse, reject NaN/Infinity/negatives/overflow, and round via ROUND_HALF_UP."""
    dec = parse_decimal(value, field_name=field_name)
    if dec < MIN_MONEY:
        raise ValueError(f"Поле «{field_name}» не может быть отрицательным.")
    rounded = round_money(dec)
    if rounded > MAX_MONEY:
        raise ValueError(f"Поле «{field_name}» превышает допустимый предел ({MAX_MONEY}).")
    return rounded


def money_to_kopecks(value: Any) -> int:
    """Convert validated monetary amount to exact integer kopecks."""
    dec = validate_non_negative_money(value)
    return int((dec * HUNDRED).to_integral_exact(rounding=ROUND_HALF_UP))


def kopecks_to_decimal(kopecks: int) -> Decimal:
    """Convert integer kopecks back to exact Decimal(0.01)."""
    return (Decimal(kopecks) / HUNDRED).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def kopecks_to_str(kopecks: int) -> str:
    """Format integer kopecks as canonical decimal string (e.g. '1600.00')."""
    return f"{kopecks_to_decimal(kopecks):.2f}"


def decimal_to_str(value: Decimal) -> str:
    """Format Decimal to 2 decimal places with ROUND_HALF_UP."""
    return f"{value.quantize(PERCENT_QUANT, rounding=ROUND_HALF_UP):.2f}"


def calc_percent(part_kopecks: int, total_kopecks: int) -> Decimal:
    """Calculate percentage strictly in Decimal with ROUND_HALF_UP."""
    if total_kopecks <= 0:
        return Decimal("0.00")
    ratio = (Decimal(part_kopecks) / Decimal(total_kopecks)) * HUNDRED
    return ratio.quantize(PERCENT_QUANT, rounding=ROUND_HALF_UP)


def calc_avg_cost_kopecks(total_cost_kopecks: int, qty: int) -> int:
    """Calculate average unit cost in kopecks using Decimal ROUND_HALF_UP."""
    if qty <= 0:
        return 0
    avg = (Decimal(total_cost_kopecks) / Decimal(qty)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(avg)
