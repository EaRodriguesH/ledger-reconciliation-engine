"""Tests for CSV and OFX bank/ledger parsers."""

from __future__ import annotations

from datetime import date

import pytest

from ledger_reconciliation.domain import TransactionSource
from ledger_reconciliation.errors import PayloadTooLargeError, ValidationError
from ledger_reconciliation.ingestion.csv_parser import MAX_IMPORT_BYTES, parse_csv_transactions
from ledger_reconciliation.ingestion.ofx_parser import parse_ofx_transactions


def test_parse_csv_valid_with_bom_and_br_date() -> None:
    csv_bytes = (
        "\ufeffdate,amount,currency,description,external_id,reference\n"
        "10/05/2026,1500.00,BRL,Recebimento Cliente Alpha,FIT-001,INV-100\n"
        "2026-05-11,-45.50,,Tarifa Bancaria,FIT-002,\n"
    ).encode("utf-8")

    txs = parse_csv_transactions(
        csv_bytes,
        source=TransactionSource.BANK,
        account_id="acct-br-01",
        default_currency="BRL",
    )
    assert len(txs) == 2
    assert txs[0].transaction_date == date(2026, 5, 10)
    assert txs[0].amount_cents == 150000
    assert txs[0].external_id == "FIT-001"
    assert txs[1].transaction_date == date(2026, 5, 11)
    assert txs[1].amount_cents == -4550
    assert txs[1].currency == "BRL"


def test_parse_csv_rejects_bad_headers_nul_and_oversized() -> None:
    with pytest.raises(ValidationError, match="missing required columns"):
        parse_csv_transactions(
            b"date,amount\n2026-05-10,10.00\n",
            source=TransactionSource.LEDGER,
            account_id="acct-1",
        )
    with pytest.raises(ValidationError, match="NUL"):
        parse_csv_transactions(
            b"date,amount,description\n2026-05-10,10.00,Bad\x00Desc\n",
            source=TransactionSource.LEDGER,
            account_id="acct-1",
        )
    with pytest.raises(ValidationError, match="extra columns"):
        parse_csv_transactions(
            b"date,amount,description\n2026-05-10,10.00,Ok,Extra\n",
            source=TransactionSource.LEDGER,
            account_id="acct-1",
        )
    with pytest.raises(PayloadTooLargeError):
        parse_csv_transactions(
            b"a" * (MAX_IMPORT_BYTES + 1),
            source=TransactionSource.LEDGER,
            account_id="acct-1",
        )


def test_parse_ofx_v1_sgml_and_cp1252() -> None:
    ofx_v1 = (
        "OFXHEADER:100\n"
        "DATA:OFXSGML\n"
        "VERSION:102\n"
        "ENCODING:USASCII\n"
        "CHARSET:1252\n\n"
        "<OFX>\n"
        "<BANKMSGSRSV1><STMTTRNRS><STMTRS>\n"
        "<CURDEF>BRL\n"
        "<BANKTRANLIST>\n"
        "<STMTTRN>\n"
        "<TRNTYPE>CREDIT\n"
        "<DTPOSTED>20260510120000[-3:BRT]\n"
        "<TRNAMT>2500.00\n"
        "<FITID>OFX-1001\n"
        "<MEMO>Liquidação Cartão Loja\n"
        "</STMTTRN>\n"
        "<STMTTRN>\n"
        "<TRNTYPE>DEBIT\n"
        "<DTPOSTED>20260511\n"
        "<TRNAMT>-89,90\n"
        "<FITID>OFX-1002\n"
        "<NAME>Fornecedor Cloud\n"
        "</STMTTRN>\n"
        "</BANKTRANLIST></STMTRS></STMTTRNRS></BANKMSGSRSV1>\n"
        "</OFX>\n"
    ).encode("cp1252")

    txs = parse_ofx_transactions(ofx_v1, account_id="acct-ofx")
    assert len(txs) == 2
    assert txs[0].amount_cents == 250000
    assert txs[0].external_id == "OFX-1001"
    assert "Liquidação" in txs[0].description
    assert txs[1].amount_cents == -8990
    assert txs[1].transaction_date == date(2026, 5, 11)


def test_parse_ofx_v2_xml() -> None:
    ofx_v2 = b"""<?xml version="1.0" encoding="UTF-8"?>
    <?OFX OFXHEADER="200" VERSION="220"?>
    <OFX>
      <BANKMSGSRSV1>
        <STMTTRNRS>
          <STMTRS>
            <CURDEF>USD</CURDEF>
            <BANKTRANLIST>
              <STMTTRN>
                <TRNTYPE>CREDIT</TRNTYPE>
                <DTPOSTED>20260601093000</DTPOSTED>
                <TRNAMT>499.95</TRNAMT>
                <FITID>XML-01</FITID>
                <REFNUM>REF-99</REFNUM>
                <NAME>Stripe Payout</NAME>
                <MEMO>Batch 44</MEMO>
              </STMTTRN>
            </BANKTRANLIST>
          </STMTRS>
        </STMTTRNRS>
      </BANKMSGSRSV1>
    </OFX>
    """
    txs = parse_ofx_transactions(ofx_v2, account_id="acct-us")
    assert len(txs) == 1
    assert txs[0].currency == "USD"
    assert txs[0].amount_cents == 49995
    assert txs[0].reference == "REF-99"
    assert txs[0].description == "Stripe Payout - Batch 44"


def test_parse_ofx_rejects_malformed_payload() -> None:
    with pytest.raises(ValidationError, match="missing <OFX>"):
        parse_ofx_transactions(b"not an ofx file", account_id="acct-1")
    with pytest.raises(ValidationError, match="any <STMTTRN>"):
        parse_ofx_transactions(b"<OFX><BANKMSGSRSV1></BANKMSGSRSV1></OFX>", account_id="acct-1")
