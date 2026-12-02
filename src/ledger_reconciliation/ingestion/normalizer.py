"""Deterministic normalization and fingerprinting for financial transactions."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from collections.abc import Sequence

from ledger_reconciliation.domain import NormalizedTransaction, RawTransaction
from ledger_reconciliation.errors import ValidationError
from ledger_reconciliation.money import validate_currency

_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_NOISE_PREFIXES = (
    "pix enviado",
    "pix recebido",
    "pix env",
    "pix rec",
    "transferencia pix",
    "transf pix",
    "pagamento boleto",
    "pagto boleto",
    "pagamento",
    "pagto",
    "compra cartao",
    "compra no debito",
    "deb auto",
    "debito automatico",
    "ted enviada",
    "ted recebida",
    "ted",
    "doc",
)


def validate_account_id(account_id: str) -> str:
    """Validate an account identifier (1-64 safe ASCII chars, no control chars)."""
    if not isinstance(account_id, str) or not _ACCOUNT_ID_RE.fullmatch(account_id):
        raise ValidationError(
            f"Invalid account_id: {account_id!r}. "
            "Must be 1-64 chars matching ^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$."
        )
    return account_id


def compute_content_hash(payload: bytes) -> str:
    """Compute a deterministic SHA-256 hex digest of raw input bytes."""
    return hashlib.sha256(payload).hexdigest()


def normalize_description(text: str) -> str:
    """Normalize a financial description into a stable, idempotent comparison string."""
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = _NON_ALNUM_RE.sub(" ", ascii_only.lower()).strip()
    if not cleaned:
        return ""

    changed = True
    while changed:
        changed = False
        for prefix in _NOISE_PREFIXES:
            if cleaned.startswith(prefix + " "):
                candidate = cleaned[len(prefix) :].strip()
                if candidate:
                    cleaned = candidate
                    changed = True
                    break

    return " ".join(cleaned.split())


def compute_fingerprint(
    tx: RawTransaction,
    normalized_description: str,
    occurrence_index: int = 0,
) -> str:
    """Compute a deterministic SHA-256 fingerprint for idempotent transaction ingestion."""
    if tx.external_id is not None and tx.external_id.strip():
        canonical = f"{tx.source.value}|{tx.account_id}|ext:{tx.external_id.strip()}"
    else:
        canonical = (
            f"{tx.source.value}|{tx.account_id}|{tx.transaction_date.isoformat()}|"
            f"{tx.amount_cents}|{tx.currency}|{normalized_description}|occ:{occurrence_index}"
        )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sanitize_text(value: str, *, field_name: str, max_length: int) -> str:
    if "\x00" in value:
        raise ValidationError(f"Field {field_name!r} cannot contain NUL characters.")
    trimmed = value.strip()
    if len(trimmed) > max_length:
        raise ValidationError(
            f"Field {field_name!r} exceeds maximum length of {max_length} characters."
        )
    return trimmed


def normalize_transactions(raw_list: Sequence[RawTransaction]) -> list[NormalizedTransaction]:
    """Validate, normalize, and fingerprint a sequence of raw transactions."""
    occurrence_counts: Counter[tuple[str, str, str, int, str, str]] = Counter()
    normalized: list[NormalizedTransaction] = []

    for raw in raw_list:
        account_id = validate_account_id(raw.account_id)
        currency = validate_currency(raw.currency)
        raw_desc = _sanitize_text(raw.description, field_name="description", max_length=500)
        if not raw_desc:
            raise ValidationError("Transaction description cannot be empty.")

        norm_desc = normalize_description(raw_desc)
        ext_id = (
            _sanitize_text(raw.external_id, field_name="external_id", max_length=128)
            if raw.external_id is not None and raw.external_id.strip()
            else None
        )
        ref = (
            _sanitize_text(raw.reference, field_name="reference", max_length=128)
            if raw.reference is not None and raw.reference.strip()
            else None
        )

        occ_index = 0
        if ext_id is None:
            key = (
                raw.source.value,
                account_id,
                raw.transaction_date.isoformat(),
                raw.amount_cents,
                currency,
                norm_desc,
            )
            occ_index = occurrence_counts[key]
            occurrence_counts[key] += 1

        clean_raw = RawTransaction(
            source=raw.source,
            account_id=account_id,
            transaction_date=raw.transaction_date,
            amount_cents=raw.amount_cents,
            currency=currency,
            description=raw_desc,
            external_id=ext_id,
            reference=ref,
        )
        fp = compute_fingerprint(clean_raw, norm_desc, occurrence_index=occ_index)
        normalized.append(
            NormalizedTransaction(
                source=raw.source,
                account_id=account_id,
                transaction_date=raw.transaction_date,
                amount_cents=raw.amount_cents,
                currency=currency,
                raw_description=raw_desc,
                normalized_description=norm_desc,
                fingerprint=fp,
                external_id=ext_id,
                reference=ref,
            )
        )

    return normalized
