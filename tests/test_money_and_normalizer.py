"""Unit and property-based tests for exact money handling and normalization."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from ledger_reconciliation.domain import RawTransaction, TransactionSource
from ledger_reconciliation.errors import InvalidMoneyError, ValidationError
from ledger_reconciliation.ingestion.normalizer import (
    normalize_description,
    normalize_transactions,
    validate_account_id,
)
from ledger_reconciliation.money import (
    MAX_ABS_CENTS,
    cents_to_decimal,
    format_cents,
    parse_money_to_cents,
    validate_currency,
)


@given(st.integers(min_value=-10_000_000_00, max_value=10_000_000_00))
@settings(max_examples=200)
def test_cents_decimal_roundtrip_property(cents: int) -> None:
    dec = cents_to_decimal(cents)
    assert parse_money_to_cents(dec) == cents
    assert parse_money_to_cents(f"{dec:.2f}") == cents


@given(st.text(max_size=120))
@settings(max_examples=150)
def test_normalize_description_is_idempotent(raw_text: str) -> None:
    once = normalize_description(raw_text)
    twice = normalize_description(once)
    assert once == twice


def test_parse_money_rejects_floats_bools_and_extra_decimals() -> None:
    with pytest.raises(InvalidMoneyError):
        parse_money_to_cents(12.34)  # type: ignore[arg-type]
    with pytest.raises(InvalidMoneyError):
        parse_money_to_cents(True)
    with pytest.raises(InvalidMoneyError):
        parse_money_to_cents("10.125")
    with pytest.raises(InvalidMoneyError):
        parse_money_to_cents(Decimal("NaN"))
    with pytest.raises(InvalidMoneyError):
        parse_money_to_cents(Decimal("Infinity"))
    with pytest.raises(InvalidMoneyError):
        parse_money_to_cents("")
    with pytest.raises(InvalidMoneyError):
        parse_money_to_cents(str(MAX_ABS_CENTS))
    with pytest.raises(InvalidMoneyError):
        parse_money_to_cents("\uff11\uff10.00")
    with pytest.raises(InvalidMoneyError):
        parse_money_to_cents("\uff11\uff10,\uff10\uff10")


def test_parse_money_supports_comma_decimal_and_formats_cleanly() -> None:
    assert parse_money_to_cents("-150,25") == -15025
    assert parse_money_to_cents("+42.5") == 4250
    assert parse_money_to_cents(10) == 1000
    assert format_cents(-15025, "BRL") == "BRL -150.25"
    assert format_cents(500) == "5.00"


def test_validate_currency_and_account_id() -> None:
    assert validate_currency("BRL") == "BRL"
    assert validate_currency("USD") == "USD"
    for bad in ("brl", " USD ", "XXX", "XAU", "US", "123"):
        with pytest.raises(ValidationError):
            validate_currency(bad)

    assert validate_account_id("acct-main_01") == "acct-main_01"
    for bad_acc in ("", " acct", "../etc", "a" * 65):
        with pytest.raises(ValidationError):
            validate_account_id(bad_acc)


def test_normalize_description_strips_accents_and_bank_noise() -> None:
    assert normalize_description("PIX ENVIADO - Padaria São José Ltda.") == "padaria sao jose ltda"
    assert normalize_description("PAGTO BOLETO Energia Elétrica") == "energia eletrica"


def test_normalize_transactions_handles_duplicate_occurrences_deterministically() -> None:
    tx1 = RawTransaction(
        source=TransactionSource.BANK,
        account_id="acct-1",
        transaction_date=date(2026, 5, 10),
        amount_cents=-1200,
        currency="BRL",
        description="Cafe Central",
    )
    tx2 = RawTransaction(
        source=TransactionSource.BANK,
        account_id="acct-1",
        transaction_date=date(2026, 5, 10),
        amount_cents=-1200,
        currency="BRL",
        description="Cafe Central",
    )
    first_run = normalize_transactions([tx1, tx2])
    second_run = normalize_transactions([tx1, tx2])

    assert first_run[0].fingerprint != first_run[1].fingerprint
    assert [t.fingerprint for t in first_run] == [t.fingerprint for t in second_run]
