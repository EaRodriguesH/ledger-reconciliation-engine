"""Strict Pydantic v2 request and response schemas for the HTTP API."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ledger_reconciliation.domain import DiscrepancyStatus


class StrictModel(BaseModel):
    """Base schema rejecting unknown fields."""

    model_config = ConfigDict(extra="forbid")


class LedgerTransactionInput(StrictModel):
    """Single internal ledger entry submitted via JSON API."""

    date: date
    amount: str = Field(
        ...,
        description="Signed monetary decimal string with at most 2 decimal places (e.g. '125.50').",
    )
    currency: str = Field(default="BRL", min_length=3, max_length=3)
    description: str = Field(..., min_length=1, max_length=500)
    external_id: str | None = Field(default=None, max_length=128)
    reference: str | None = Field(default=None, max_length=128)

    @field_validator("amount", mode="before")
    @classmethod
    def _reject_float_and_bool(cls, value: Any) -> Any:
        if isinstance(value, (bool, float)):
            raise ValueError("amount must be a decimal string, never float or boolean.")
        if isinstance(value, int):
            return str(value)
        return value


class LedgerJsonImportRequest(StrictModel):
    """Batch JSON import request for internal ledger entries."""

    account_id: str = Field(..., min_length=1, max_length=64)
    transactions: list[LedgerTransactionInput] = Field(..., min_length=1, max_length=10_000)


class ImportBatchResponse(StrictModel):
    """Response payload describing an import batch."""

    batch_id: int
    source: str
    account_id: str
    file_format: str
    filename: str
    content_hash: str
    duplicate_batch: bool
    total_rows: int
    inserted_rows: int
    skipped_duplicates: int
    created_at: datetime


class MatchConfigInput(StrictModel):
    """Configurable layered matching tolerances."""

    date_tolerance_days: int = Field(default=2, ge=0, le=30)
    similarity_date_tolerance_days: int = Field(default=3, ge=0, le=30)
    amount_tolerance_cents: int = Field(default=0, ge=0, le=1_000_000)
    min_description_similarity: float = Field(default=0.65, ge=0.0, le=1.0)
    group_date_tolerance_days: int = Field(default=2, ge=0, le=30)
    max_group_size: int = Field(default=5, ge=2, le=6)
    max_group_candidates: int = Field(default=25, ge=2, le=40)
    max_group_combinations: int = Field(default=50_000, ge=100, le=100_000)


class ReconciliationRequest(StrictModel):
    """Request body to trigger a reconciliation run."""

    account_id: str = Field(..., min_length=1, max_length=64)
    date_from: date | None = None
    date_to: date | None = None
    config: MatchConfigInput = Field(default_factory=MatchConfigInput)


class DiscrepancyResolutionRequest(StrictModel):
    """Request body to resolve or ignore an open discrepancy."""

    status: Literal["RESOLVED", "IGNORED"]
    note: str = Field(..., min_length=1, max_length=500)
    actor: str = Field(default="analyst", min_length=1, max_length=100)

    def to_status_enum(self) -> DiscrepancyStatus:
        return DiscrepancyStatus(self.status)


class HealthResponse(StrictModel):
    """Health check response."""

    status: str
    schema_migrations: list[str]
