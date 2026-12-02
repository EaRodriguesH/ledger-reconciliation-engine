"""SQLAlchemy 2.0 ORM models for the ledger reconciliation engine."""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy import (
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


class ImportBatch(Base):
    """Represents one imported file or JSON payload batch."""

    __tablename__ = "import_batches"
    __table_args__ = (
        UniqueConstraint("source", "account_id", "content_hash", name="uq_batch_source_acct_hash"),
        UniqueConstraint("idempotency_key", name="uq_batch_idempotency_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False)
    file_format: Mapped[str] = mapped_column(String(16), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    total_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    inserted_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped_duplicates: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )

    transactions: Mapped[list[TransactionRecord]] = relationship(
        back_populates="batch", cascade="all, delete-orphan"
    )


class TransactionRecord(Base):
    """Normalized bank or internal ledger transaction."""

    __tablename__ = "transactions"
    __table_args__ = (
        UniqueConstraint(
            "source", "account_id", "fingerprint", name="uq_tx_source_account_fingerprint"
        ),
        Index("ix_tx_account_source_date", "account_id", "source", "transaction_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("import_batches.id", ondelete="CASCADE"), nullable=False
    )
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False)
    transaction_date: Mapped[date] = mapped_column(Date, nullable=False)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    raw_description: Mapped[str] = mapped_column(String(500), nullable=False)
    normalized_description: Mapped[str] = mapped_column(String(500), nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )

    batch: Mapped[ImportBatch] = relationship(back_populates="transactions")


class ReconciliationRun(Base):
    """One execution of the layered reconciliation engine."""

    __tablename__ = "reconciliation_runs"
    __table_args__ = (Index("ix_runs_account_created", "account_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    date_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    date_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    config_json: Mapped[str] = mapped_column(Text, nullable=False)
    summary_json: Mapped[str] = mapped_column(Text, nullable=False)
    bank_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ledger_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    matched_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    discrepancy_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    matches: Mapped[list[MatchGroup]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )
    discrepancies: Mapped[list[Discrepancy]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )


class MatchGroup(Base):
    """A matched group (1-to-1, 1-to-N, or N-to-1) within a reconciliation run."""

    __tablename__ = "match_groups"
    __table_args__ = (Index("ix_match_groups_run", "run_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("reconciliation_runs.id", ondelete="CASCADE"), nullable=False
    )
    layer: Mapped[str] = mapped_column(String(32), nullable=False)
    bank_total_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    ledger_total_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    amount_diff_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    date_diff_days: Mapped[int] = mapped_column(Integer, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    rationale: Mapped[str] = mapped_column(String(500), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )

    run: Mapped[ReconciliationRun] = relationship(back_populates="matches")
    items: Mapped[list[MatchGroupItem]] = relationship(
        back_populates="match_group", cascade="all, delete-orphan"
    )


class MatchGroupItem(Base):
    """Join item linking a transaction to a match group."""

    __tablename__ = "match_group_items"
    __table_args__ = (
        UniqueConstraint("match_group_id", "transaction_id", name="uq_match_item_group_tx"),
        Index("ix_match_items_tx", "transaction_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    match_group_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("match_groups.id", ondelete="CASCADE"), nullable=False
    )
    transaction_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("transactions.id", ondelete="CASCADE"), nullable=False
    )
    side: Mapped[str] = mapped_column(String(16), nullable=False)

    match_group: Mapped[MatchGroup] = relationship(back_populates="items")
    transaction: Mapped[TransactionRecord] = relationship()


class Discrepancy(Base):
    """Divergence detected during a reconciliation run."""

    __tablename__ = "discrepancies"
    __table_args__ = (
        Index("ix_discrepancies_run_status", "run_id", "status"),
        Index("ix_discrepancies_type", "discrepancy_type"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("reconciliation_runs.id", ondelete="CASCADE"), nullable=False
    )
    discrepancy_type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="OPEN")
    source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    transaction_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("transactions.id", ondelete="SET NULL"), nullable=True
    )
    match_group_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("match_groups.id", ondelete="SET NULL"), nullable=True
    )
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    details: Mapped[str] = mapped_column(String(500), nullable=False)
    resolution_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )

    run: Mapped[ReconciliationRun] = relationship(back_populates="discrepancies")


class AuditEvent(Base):
    """Append-only audit trail of all significant actions."""

    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_entity_created", "entity_type", "entity_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(64), nullable=False)
    actor: Mapped[str] = mapped_column(String(100), nullable=False, default="system")
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )
