"""Reconciliation summary computation and safe CSV/JSON report generation."""

from __future__ import annotations

import csv
import io
from collections import Counter
from typing import Any

from ledger_reconciliation.db.models import Discrepancy, MatchGroup, ReconciliationRun
from ledger_reconciliation.domain import EngineTransaction, ReconciliationOutcome
from ledger_reconciliation.money import cents_to_decimal

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_csv_cell(value: str) -> str:
    """Neutralize spreadsheet formula injection and strip CR characters."""
    cleaned = value.replace("\r", " ").replace("\n", " ")
    if cleaned and cleaned[0] in _FORMULA_PREFIXES:
        return "'" + cleaned
    return cleaned


def build_run_summary(
    bank_txs: list[EngineTransaction],
    ledger_txs: list[EngineTransaction],
    outcome: ReconciliationOutcome,
) -> dict[str, Any]:
    """Build a JSON-serializable financial summary of a reconciliation run."""
    bank_total_cents = sum(tx.amount_cents for tx in bank_txs)
    ledger_total_cents = sum(tx.amount_cents for tx in ledger_txs)
    matched_bank_ids = {tx_id for m in outcome.matches for tx_id in m.bank_tx_ids}
    matched_ledger_ids = {tx_id for m in outcome.matches for tx_id in m.ledger_tx_ids}

    matched_bank_cents = sum(tx.amount_cents for tx in bank_txs if tx.id in matched_bank_ids)
    matched_ledger_cents = sum(tx.amount_cents for tx in ledger_txs if tx.id in matched_ledger_ids)

    total_items = len(bank_txs) + len(ledger_txs)
    matched_items = len(matched_bank_ids) + len(matched_ledger_ids)
    match_rate_pct = round((matched_items / total_items) * 100.0, 2) if total_items > 0 else 100.0

    layer_counts = Counter(m.layer.value for m in outcome.matches)
    discrepancy_counts = Counter(d.discrepancy_type.value for d in outcome.discrepancies)

    return {
        "bank_count": len(bank_txs),
        "ledger_count": len(ledger_txs),
        "matched_bank_count": len(matched_bank_ids),
        "matched_ledger_count": len(matched_ledger_ids),
        "unmatched_bank_count": len(outcome.unmatched_bank_ids),
        "unmatched_ledger_count": len(outcome.unmatched_ledger_ids),
        "match_group_count": len(outcome.matches),
        "discrepancy_count": len(outcome.discrepancies),
        "match_rate_pct": match_rate_pct,
        "bank_total_cents": bank_total_cents,
        "bank_total": f"{cents_to_decimal(bank_total_cents):.2f}",
        "ledger_total_cents": ledger_total_cents,
        "ledger_total": f"{cents_to_decimal(ledger_total_cents):.2f}",
        "net_difference_cents": bank_total_cents - ledger_total_cents,
        "net_difference": f"{cents_to_decimal(bank_total_cents - ledger_total_cents):.2f}",
        "matched_bank_cents": matched_bank_cents,
        "matched_ledger_cents": matched_ledger_cents,
        "matches_by_layer": dict(sorted(layer_counts.items())),
        "discrepancies_by_type": dict(sorted(discrepancy_counts.items())),
    }


def render_discrepancies_csv(
    run: ReconciliationRun,
    discrepancies: list[Discrepancy],
) -> str:
    """Export discrepancies for a reconciliation run as a formula-safe UTF-8 CSV."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(
        [
            "run_id",
            "account_id",
            "discrepancy_id",
            "type",
            "status",
            "source",
            "transaction_id",
            "match_group_id",
            "currency",
            "amount_cents",
            "amount",
            "details",
            "resolution_note",
            "resolved_by",
        ]
    )
    for item in discrepancies:
        writer.writerow(
            [
                run.id,
                sanitize_csv_cell(run.account_id),
                item.id,
                item.discrepancy_type,
                item.status,
                item.source or "",
                item.transaction_id if item.transaction_id is not None else "",
                item.match_group_id if item.match_group_id is not None else "",
                item.currency,
                item.amount_cents,
                f"{cents_to_decimal(item.amount_cents):.2f}",
                sanitize_csv_cell(item.details),
                sanitize_csv_cell(item.resolution_note or ""),
                sanitize_csv_cell(item.resolved_by or ""),
            ]
        )
    return buffer.getvalue()


def serialize_match_group(group: MatchGroup) -> dict[str, Any]:
    """Convert a MatchGroup ORM entity into a JSON-ready dictionary."""
    bank_ids = sorted(item.transaction_id for item in group.items if item.side == "BANK")
    ledger_ids = sorted(item.transaction_id for item in group.items if item.side == "LEDGER")
    return {
        "id": group.id,
        "layer": group.layer,
        "bank_transaction_ids": bank_ids,
        "ledger_transaction_ids": ledger_ids,
        "bank_total_cents": group.bank_total_cents,
        "bank_total": f"{cents_to_decimal(group.bank_total_cents):.2f}",
        "ledger_total_cents": group.ledger_total_cents,
        "ledger_total": f"{cents_to_decimal(group.ledger_total_cents):.2f}",
        "amount_diff_cents": group.amount_diff_cents,
        "amount_diff": f"{cents_to_decimal(group.amount_diff_cents):.2f}",
        "date_diff_days": group.date_diff_days,
        "confidence": group.confidence,
        "rationale": group.rationale,
    }


def serialize_discrepancy(item: Discrepancy) -> dict[str, Any]:
    """Convert a Discrepancy ORM entity into a JSON-ready dictionary."""
    return {
        "id": item.id,
        "run_id": item.run_id,
        "discrepancy_type": item.discrepancy_type,
        "status": item.status,
        "source": item.source,
        "transaction_id": item.transaction_id,
        "match_group_id": item.match_group_id,
        "amount_cents": item.amount_cents,
        "amount": f"{cents_to_decimal(item.amount_cents):.2f}",
        "currency": item.currency,
        "details": item.details,
        "resolution_note": item.resolution_note,
        "resolved_by": item.resolved_by,
        "resolved_at": item.resolved_at.isoformat() if item.resolved_at else None,
        "created_at": item.created_at.isoformat(),
    }
