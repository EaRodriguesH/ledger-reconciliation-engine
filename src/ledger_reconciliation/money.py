"""Exact monetary utilities backed by Decimal and integer cents."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from ledger_reconciliation.errors import InvalidMoneyError, ValidationError

MAX_ABS_CENTS = 99_999_999_999_99  # 999,999,999,999.99 (safe for 64-bit SQLite INTEGER)
_TWO_PLACES = Decimal("0.01")
_HUNDRED = Decimal("100")

# Circulating ISO-4217 currencies commonly used in financial ledgers (rejects XXX/XTS/metals)
_NON_CIRCULATING_ISO4217 = frozenset(
    {
        "XXX",
        "XTS",
        "XAU",
        "XAG",
        "XPT",
        "XPD",
        "XBA",
        "XBB",
        "XBC",
        "XBD",
        "XDR",
        "XSU",
        "XUA",
    }
)
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$", re.ASCII)
_STRICT_DECIMAL_RE = re.compile(r"^[+-]?[0-9]+(?:\.[0-9]{1,2})?$", re.ASCII)
_COMMA_DECIMAL_RE = re.compile(r"^[+-]?[0-9]+,[0-9]{1,2}$", re.ASCII)


def validate_currency(code: str) -> str:
    """Validate an ISO-4217 3-letter currency code (strict uppercase, no surrounding spaces)."""
    if not isinstance(code, str) or not _CURRENCY_RE.fullmatch(code):
        raise ValidationError(
            f"Invalid currency code: {code!r}. Expected 3 uppercase ASCII letters (ISO-4217)."
        )
    if code in _NON_CIRCULATING_ISO4217:
        raise ValidationError(f"Non-circulating ISO-4217 currency code is not allowed: {code!r}.")
    return code


def parse_money_to_cents(raw: Decimal | str | int) -> int:
    """Parse a Decimal, string, or integer currency unit into exact integer cents.

    Rejects floats, booleans, NaN/Infinity, more than 2 decimal places, and values
    exceeding MAX_ABS_CENTS.
    """
    if isinstance(raw, bool):
        raise InvalidMoneyError("Boolean values are not valid monetary amounts.")
    if isinstance(raw, float):
        raise InvalidMoneyError(
            "Floating-point values are forbidden for monetary amounts; use Decimal or string."
        )

    decimal_value: Decimal
    if isinstance(raw, int):
        decimal_value = Decimal(raw)
    elif isinstance(raw, Decimal):
        decimal_value = raw
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            raise InvalidMoneyError("Monetary amount cannot be empty.")
        if _COMMA_DECIMAL_RE.fullmatch(cleaned):
            cleaned = cleaned.replace(",", ".")
        elif not _STRICT_DECIMAL_RE.fullmatch(cleaned):
            raise InvalidMoneyError(
                f"Invalid monetary format {raw!r}. Expected signed decimal with at most 2 places."
            )
        try:
            decimal_value = Decimal(cleaned)
        except InvalidOperation as exc:
            raise InvalidMoneyError(f"Could not parse monetary amount {raw!r}.") from exc
    else:
        raise InvalidMoneyError(f"Unsupported monetary type: {type(raw).__name__}.")

    if not decimal_value.is_finite():
        raise InvalidMoneyError(f"Non-finite monetary value is not allowed: {raw!r}.")

    scaled = decimal_value * _HUNDRED
    if scaled != scaled.to_integral_value():
        raise InvalidMoneyError(
            f"Monetary amount {raw!r} has more than 2 decimal places; "
            "silent rounding is not permitted."
        )

    cents = int(scaled)
    if abs(cents) > MAX_ABS_CENTS:
        raise InvalidMoneyError(
            f"Monetary amount {raw!r} exceeds maximum supported magnitude ({MAX_ABS_CENTS} cents)."
        )
    return cents


def cents_to_decimal(cents: int) -> Decimal:
    """Convert integer cents to a Decimal with exactly two decimal places."""
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise InvalidMoneyError("Cents value must be a plain integer.")
    if abs(cents) > MAX_ABS_CENTS:
        raise InvalidMoneyError(f"Cents value {cents} exceeds maximum supported magnitude.")
    return (Decimal(cents) / _HUNDRED).quantize(_TWO_PLACES)


def format_cents(cents: int, currency: str | None = None) -> str:
    """Format integer cents as a fixed 2-decimal string, optionally prefixed with currency."""
    amount_str = f"{cents_to_decimal(cents):.2f}"
    if currency is not None:
        return f"{validate_currency(currency)} {amount_str}"
    return amount_str
