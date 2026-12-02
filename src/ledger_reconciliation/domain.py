"""Immutable domain data structures and enumerations."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum


class TransactionSource(StrEnum):
    """Origin of a financial transaction."""

    BANK = "BANK"
    LEDGER = "LEDGER"


class ImportFormat(StrEnum):
    """Supported ingestion file formats."""

    CSV = "CSV"
    OFX = "OFX"
    JSON = "JSON"


class MatchLayer(StrEnum):
    """Ordered matching layers executed by the reconciliation engine."""

    EXACT = "EXACT"
    AMOUNT_DATE_TOLERANCE = "AMOUNT_DATE_TOLERANCE"
    DESCRIPTION_SIMILARITY = "DESCRIPTION_SIMILARITY"
    GROUPED_ONE_TO_MANY = "GROUPED_ONE_TO_MANY"
    GROUPED_MANY_TO_ONE = "GROUPED_MANY_TO_ONE"


class DiscrepancyType(StrEnum):
    """Classification of reconciliation discrepancies."""

    MISSING_IN_LEDGER = "MISSING_IN_LEDGER"
    MISSING_IN_BANK = "MISSING_IN_BANK"
    AMOUNT_MISMATCH = "AMOUNT_MISMATCH"
    DUPLICATE_SUSPECT = "DUPLICATE_SUSPECT"


class DiscrepancyStatus(StrEnum):
    """Lifecycle status of a logged discrepancy."""

    OPEN = "OPEN"
    RESOLVED = "RESOLVED"
    IGNORED = "IGNORED"


class RunStatus(StrEnum):
    """Status of a reconciliation execution."""

    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


@dataclass(frozen=True, slots=True)
class RawTransaction:
    """Parsed transaction prior to normalization and persistence."""

    source: TransactionSource
    account_id: str
    transaction_date: date
    amount_cents: int
    currency: str
    description: str
    external_id: str | None = None
    reference: str | None = None


@dataclass(frozen=True, slots=True)
class NormalizedTransaction:
    """Normalized transaction ready for persistence and deterministic matching."""

    source: TransactionSource
    account_id: str
    transaction_date: date
    amount_cents: int
    currency: str
    raw_description: str
    normalized_description: str
    fingerprint: str
    external_id: str | None = None
    reference: str | None = None


@dataclass(frozen=True, slots=True)
class EngineTransaction:
    """In-memory transaction representation consumed by the matching engine."""

    id: int
    source: TransactionSource
    account_id: str
    transaction_date: date
    amount_cents: int
    currency: str
    raw_description: str
    normalized_description: str
    external_id: str | None = None
    reference: str | None = None


@dataclass(frozen=True, slots=True)
class MatchConfig:
    """Configuration parameters for the layered matching pipeline."""

    date_tolerance_days: int = 2
    similarity_date_tolerance_days: int = 3
    amount_tolerance_cents: int = 0
    min_description_similarity: float = 0.65
    group_date_tolerance_days: int = 2
    max_group_size: int = 5
    max_group_candidates: int = 25
    max_group_combinations: int = 50_000

    def __post_init__(self) -> None:
        if self.date_tolerance_days < 0 or self.date_tolerance_days > 30:
            raise ValueError("date_tolerance_days must be between 0 and 30.")
        if self.similarity_date_tolerance_days < 0 or self.similarity_date_tolerance_days > 30:
            raise ValueError("similarity_date_tolerance_days must be between 0 and 30.")
        if self.amount_tolerance_cents < 0 or self.amount_tolerance_cents > 1_000_000:
            raise ValueError("amount_tolerance_cents must be between 0 and 1_000_000.")
        if not (0.0 <= self.min_description_similarity <= 1.0):
            raise ValueError("min_description_similarity must be between 0.0 and 1.0.")
        if self.group_date_tolerance_days < 0 or self.group_date_tolerance_days > 30:
            raise ValueError("group_date_tolerance_days must be between 0 and 30.")
        if self.max_group_size < 2 or self.max_group_size > 6:
            raise ValueError("max_group_size must be between 2 and 6.")
        if self.max_group_candidates < 2 or self.max_group_candidates > 40:
            raise ValueError("max_group_candidates must be between 2 and 40.")
        if self.max_group_combinations < 100 or self.max_group_combinations > 100_000:
            raise ValueError("max_group_combinations must be between 100 and 100_000.")


@dataclass(frozen=True, slots=True)
class MatchCandidate:
    """A single reconciliation match produced by one layer."""

    layer: MatchLayer
    bank_tx_ids: tuple[int, ...]
    ledger_tx_ids: tuple[int, ...]
    bank_total_cents: int
    ledger_total_cents: int
    amount_diff_cents: int
    date_diff_days: int
    confidence: float
    rationale: str


@dataclass(frozen=True, slots=True)
class DiscrepancyCandidate:
    """A discrepancy detected during reconciliation."""

    discrepancy_type: DiscrepancyType
    source: TransactionSource | None
    transaction_id: int | None
    match_index: int | None
    amount_cents: int
    currency: str
    details: str


@dataclass(frozen=True, slots=True)
class ReconciliationOutcome:
    """Complete deterministic result of running the matcher over bank and ledger entries."""

    matches: tuple[MatchCandidate, ...] = field(default_factory=tuple)
    discrepancies: tuple[DiscrepancyCandidate, ...] = field(default_factory=tuple)
    unmatched_bank_ids: tuple[int, ...] = field(default_factory=tuple)
    unmatched_ledger_ids: tuple[int, ...] = field(default_factory=tuple)
