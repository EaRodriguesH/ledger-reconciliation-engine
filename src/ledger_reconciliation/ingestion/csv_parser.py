"""Strict CSV parser for bank statements and internal ledger exports."""

from __future__ import annotations

import csv
import io
from datetime import date, datetime

from ledger_reconciliation.domain import RawTransaction, TransactionSource
from ledger_reconciliation.errors import PayloadTooLargeError, ValidationError
from ledger_reconciliation.ingestion.normalizer import validate_account_id
from ledger_reconciliation.money import parse_money_to_cents, validate_currency

MAX_IMPORT_BYTES = 10 * 1024 * 1024  # 10 MiB
REQUIRED_COLUMNS = frozenset({"date", "amount", "description"})


def _parse_date(raw: str, *, row_number: int) -> date:
    cleaned = raw.strip()
    if not cleaned:
        raise ValidationError(f"CSV row {row_number}: date cannot be empty.")
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    raise ValidationError(
        f"CSV row {row_number}: invalid date {raw!r}. Expected YYYY-MM-DD or DD/MM/YYYY."
    )


def parse_csv_transactions(
    payload: bytes,
    *,
    source: TransactionSource,
    account_id: str,
    default_currency: str = "BRL",
) -> list[RawTransaction]:
    """Parse UTF-8 CSV bytes into RawTransaction records."""
    validate_account_id(account_id)
    currency_default = validate_currency(default_currency)

    if len(payload) > MAX_IMPORT_BYTES:
        raise PayloadTooLargeError(f"CSV payload exceeds maximum size of {MAX_IMPORT_BYTES} bytes.")
    if b"\x00" in payload:
        raise ValidationError("CSV payload contains invalid NUL bytes.")
    if not payload.strip():
        raise ValidationError("CSV payload is empty.")

    try:
        decoded = payload.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationError("CSV payload must be valid UTF-8.") from exc

    reader = csv.DictReader(io.StringIO(decoded, newline=""))
    if reader.fieldnames is None:
        raise ValidationError("CSV payload is missing a header row.")

    normalized_headers = [h.strip().lower() for h in reader.fieldnames if h is not None]
    if len(set(normalized_headers)) != len(normalized_headers):
        raise ValidationError("CSV header contains duplicate column names.")

    missing = REQUIRED_COLUMNS - set(normalized_headers)
    if missing:
        missing_sorted = ", ".join(sorted(missing))
        raise ValidationError(f"CSV header is missing required columns: {missing_sorted}.")

    header_map = {h.strip().lower(): h for h in reader.fieldnames if h is not None}
    transactions: list[RawTransaction] = []

    for row_index, row in enumerate(reader, start=2):
        if None in row:
            raise ValidationError(f"CSV row {row_index}: extra columns detected beyond header.")

        raw_values = [v.strip() for v in row.values() if isinstance(v, str)]
        if not any(raw_values):
            continue

        raw_date = row.get(header_map["date"]) or ""
        raw_amount = row.get(header_map["amount"]) or ""
        raw_desc = row.get(header_map["description"]) or ""

        tx_date = _parse_date(raw_date, row_number=row_index)
        try:
            amount_cents = parse_money_to_cents(raw_amount)
        except ValidationError as exc:
            raise ValidationError(f"CSV row {row_index}: {exc.message}") from exc

        if not raw_desc.strip():
            raise ValidationError(f"CSV row {row_index}: description cannot be empty.")

        raw_currency = (
            (row.get(header_map["currency"]) or "").strip().upper()
            if "currency" in header_map
            else ""
        )
        tx_currency = validate_currency(raw_currency) if raw_currency else currency_default

        ext_id = (
            (row.get(header_map["external_id"]) or "").strip() or None
            if "external_id" in header_map
            else None
        )
        reference = (
            (row.get(header_map["reference"]) or "").strip() or None
            if "reference" in header_map
            else None
        )

        transactions.append(
            RawTransaction(
                source=source,
                account_id=account_id,
                transaction_date=tx_date,
                amount_cents=amount_cents,
                currency=tx_currency,
                description=raw_desc.strip(),
                external_id=ext_id,
                reference=reference,
            )
        )

    return transactions
