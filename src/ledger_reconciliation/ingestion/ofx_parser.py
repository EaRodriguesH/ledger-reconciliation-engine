"""Pure-Python OFX 1.x (SGML) and OFX 2.x (XML) bank statement parser."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import date, datetime

from ledger_reconciliation.domain import RawTransaction, TransactionSource
from ledger_reconciliation.errors import PayloadTooLargeError, ValidationError
from ledger_reconciliation.ingestion.csv_parser import MAX_IMPORT_BYTES
from ledger_reconciliation.ingestion.normalizer import validate_account_id
from ledger_reconciliation.money import parse_money_to_cents, validate_currency

_STMTTRN_BLOCK_RE = re.compile(r"<STMTTRN>(.*?)</STMTTRN>", re.IGNORECASE | re.DOTALL)
_SGML_TAG_RE = re.compile(r"<([A-Z0-9_]+)>([^<\r\n]+)", re.IGNORECASE)
_CURDEF_RE = re.compile(r"<CURDEF>([A-Za-z]{3})", re.IGNORECASE)
_OFX_DATE_RE = re.compile(r"^(\d{8})")


def _decode_ofx(payload: bytes) -> str:
    if len(payload) > MAX_IMPORT_BYTES:
        raise PayloadTooLargeError(f"OFX payload exceeds maximum size of {MAX_IMPORT_BYTES} bytes.")
    if b"\x00" in payload:
        raise ValidationError("OFX payload contains invalid NUL bytes.")
    if not payload.strip():
        raise ValidationError("OFX payload is empty.")

    try:
        return payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        header_preview = payload[:512].decode("ascii", errors="ignore").upper()
        if "CHARSET:1252" in header_preview or "ENCODING:USASCII" in header_preview:
            return payload.decode("cp1252")
        raise ValidationError(
            "OFX payload must be valid UTF-8 (or declare CHARSET:1252 in OFX 1.x headers)."
        ) from None


def _parse_ofx_date(raw: str, *, tx_index: int) -> date:
    match = _OFX_DATE_RE.match(raw.strip())
    if not match:
        raise ValidationError(f"OFX transaction #{tx_index}: invalid DTPOSTED value {raw!r}.")
    try:
        return datetime.strptime(match.group(1), "%Y%m%d").date()
    except ValueError as exc:
        raise ValidationError(
            f"OFX transaction #{tx_index}: invalid calendar date {raw!r}."
        ) from exc


def _extract_xml_transactions(
    text: str,
    *,
    account_id: str,
    default_currency: str,
) -> list[RawTransaction]:
    xml_start = text.find("<OFX")
    if xml_start < 0:
        xml_start = text.find("<ofx")
    if xml_start < 0:
        raise ValidationError("OFX XML payload does not contain an <OFX> root element.")

    try:
        root = ET.fromstring(text[xml_start:])
    except ET.ParseError as exc:
        raise ValidationError(f"Malformed OFX XML payload: {exc}") from exc

    curdef_el = root.find(".//CURDEF")
    currency = (
        validate_currency(curdef_el.text.strip().upper())
        if curdef_el is not None and curdef_el.text and curdef_el.text.strip()
        else default_currency
    )

    stmt_nodes = root.findall(".//STMTTRN")
    if not stmt_nodes:
        raise ValidationError("OFX payload does not contain any <STMTTRN> transactions.")

    results: list[RawTransaction] = []
    for idx, node in enumerate(stmt_nodes, start=1):
        fields: dict[str, str] = {}
        for child in node:
            tag = child.tag.split("}")[-1].upper()
            if child.text is not None and child.text.strip():
                fields[tag] = child.text.strip()
        results.append(
            _build_transaction(
                fields, tx_index=idx, account_id=account_id, default_currency=currency
            )
        )
    return results


def _extract_sgml_transactions(
    text: str,
    *,
    account_id: str,
    default_currency: str,
) -> list[RawTransaction]:
    cur_match = _CURDEF_RE.search(text)
    currency = (
        validate_currency(cur_match.group(1).strip().upper())
        if cur_match is not None
        else default_currency
    )

    blocks = _STMTTRN_BLOCK_RE.findall(text)
    if not blocks:
        raise ValidationError("OFX payload does not contain any <STMTTRN> transactions.")

    results: list[RawTransaction] = []
    for idx, block in enumerate(blocks, start=1):
        fields: dict[str, str] = {}
        for tag, value in _SGML_TAG_RE.findall(block):
            cleaned = value.strip()
            if cleaned:
                fields[tag.upper()] = cleaned
        results.append(
            _build_transaction(
                fields, tx_index=idx, account_id=account_id, default_currency=currency
            )
        )
    return results


def _build_transaction(
    fields: dict[str, str],
    *,
    tx_index: int,
    account_id: str,
    default_currency: str,
) -> RawTransaction:
    raw_date = fields.get("DTPOSTED")
    raw_amount = fields.get("TRNAMT")
    if not raw_date:
        raise ValidationError(f"OFX transaction #{tx_index}: missing DTPOSTED.")
    if not raw_amount:
        raise ValidationError(f"OFX transaction #{tx_index}: missing TRNAMT.")

    tx_date = _parse_ofx_date(raw_date, tx_index=tx_index)
    try:
        amount_cents = parse_money_to_cents(raw_amount)
    except ValidationError as exc:
        raise ValidationError(f"OFX transaction #{tx_index}: {exc.message}") from exc

    name = fields.get("NAME", "")
    memo = fields.get("MEMO", "")
    if name and memo and memo.lower() not in name.lower():
        description = f"{name} - {memo}"
    else:
        description = name or memo or fields.get("TRNTYPE", "OFX TRANSACTION")

    tx_currency = (
        validate_currency(fields["CURRENCY"].upper()) if "CURRENCY" in fields else default_currency
    )

    return RawTransaction(
        source=TransactionSource.BANK,
        account_id=account_id,
        transaction_date=tx_date,
        amount_cents=amount_cents,
        currency=tx_currency,
        description=description,
        external_id=fields.get("FITID"),
        reference=fields.get("REFNUM") or fields.get("CHECKNUM"),
    )


def parse_ofx_transactions(
    payload: bytes,
    *,
    account_id: str,
    default_currency: str = "BRL",
) -> list[RawTransaction]:
    """Parse OFX 1.x (SGML) or OFX 2.x (XML) bytes into bank RawTransaction records."""
    validate_account_id(account_id)
    currency_default = validate_currency(default_currency)
    text = _decode_ofx(payload)

    if "<OFX" not in text.upper():
        raise ValidationError("Invalid OFX payload: missing <OFX> root marker.")

    is_xml = text.lstrip().startswith("<?xml") or '<?OFX OFXHEADER="200"' in text.upper()
    if is_xml:
        return _extract_xml_transactions(
            text, account_id=account_id, default_currency=currency_default
        )
    return _extract_sgml_transactions(
        text, account_id=account_id, default_currency=currency_default
    )
