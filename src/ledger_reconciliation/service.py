"""Transactional application service for ingestion, reconciliation, and audit trail."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from ledger_reconciliation.db.models import (
    AuditEvent,
    Discrepancy,
    ImportBatch,
    MatchGroup,
    MatchGroupItem,
    ReconciliationRun,
    TransactionRecord,
)
from ledger_reconciliation.domain import (
    DiscrepancyStatus,
    EngineTransaction,
    ImportFormat,
    MatchConfig,
    RawTransaction,
    RunStatus,
    TransactionSource,
)
from ledger_reconciliation.errors import (
    ConflictError,
    InvalidStateTransitionError,
    NotFoundError,
    UnsupportedFormatError,
    ValidationError,
)
from ledger_reconciliation.ingestion import (
    compute_content_hash,
    normalize_transactions,
    parse_csv_transactions,
    parse_ofx_transactions,
    validate_account_id,
)
from ledger_reconciliation.matching import reconcile_transactions
from ledger_reconciliation.reporting import build_run_summary


@dataclass(frozen=True, slots=True)
class ImportResult:
    """Result returned by bank or ledger import operations."""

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


def _record_audit(
    session: Session,
    *,
    event_type: str,
    entity_type: str,
    entity_id: str,
    actor: str,
    payload: dict[str, Any],
) -> AuditEvent:
    event = AuditEvent(
        event_type=event_type,
        entity_type=entity_type,
        entity_id=entity_id,
        actor=actor,
        payload_json=json.dumps(payload, sort_keys=True),
        created_at=datetime.now(UTC),
    )
    session.add(event)
    return event


def _sanitize_filename(filename: str) -> str:
    if "\x00" in filename:
        raise ValidationError("Filename cannot contain NUL characters.")
    if ".." in filename or "/" in filename or "\\" in filename:
        cleaned = Path(filename).name
        if not cleaned or cleaned in {".", ".."} or ".." in filename:
            raise ValidationError(f"Invalid filename {filename!r}: path traversal is not allowed.")
    cleaned = Path(filename).name.strip()
    if not cleaned or len(cleaned) > 255:
        raise ValidationError("Filename must be between 1 and 255 characters.")
    return cleaned


def _validate_idempotency_key(key: str | None) -> str | None:
    if key is None:
        return None
    trimmed = key.strip()
    if not trimmed:
        raise ValidationError("Idempotency-Key cannot be empty or whitespace.")
    if len(trimmed) > 128 or "\x00" in trimmed:
        raise ValidationError("Idempotency-Key must be <= 128 chars without NUL bytes.")
    return trimmed


def detect_bank_format(filename: str, explicit_format: str = "auto") -> ImportFormat:
    """Resolve bank statement format from explicit option or filename extension."""
    fmt = explicit_format.strip().lower()
    if fmt == "csv":
        return ImportFormat.CSV
    if fmt == "ofx":
        return ImportFormat.OFX
    if fmt != "auto":
        raise UnsupportedFormatError(
            f"Unsupported bank format {explicit_format!r}. Supported: auto, csv, ofx."
        )

    suffix = Path(filename).suffix.lower()
    if suffix == ".csv":
        return ImportFormat.CSV
    if suffix in {".ofx", ".qfx"}:
        return ImportFormat.OFX
    raise UnsupportedFormatError(
        f"Cannot infer format from filename {filename!r}. Use .csv/.ofx or specify format."
    )


class ReconciliationService:
    """Orchestrates ingestion, idempotency, layered matching, resolution, and audit logs."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def import_bank_file(
        self,
        payload: bytes,
        *,
        filename: str,
        account_id: str,
        file_format: str = "auto",
        default_currency: str = "BRL",
        idempotency_key: str | None = None,
        actor: str = "system",
    ) -> ImportResult:
        """Ingest a CSV or OFX bank statement with full idempotency and audit logging."""
        safe_name = _sanitize_filename(filename)
        validated_account = validate_account_id(account_id)
        resolved_format = detect_bank_format(safe_name, file_format)
        idem_key = _validate_idempotency_key(idempotency_key)

        if resolved_format == ImportFormat.CSV:
            raw_txs = parse_csv_transactions(
                payload,
                source=TransactionSource.BANK,
                account_id=validated_account,
                default_currency=default_currency,
            )
        else:
            raw_txs = parse_ofx_transactions(
                payload,
                account_id=validated_account,
                default_currency=default_currency,
            )

        return self._persist_batch(
            raw_txs=raw_txs,
            source=TransactionSource.BANK,
            account_id=validated_account,
            file_format=resolved_format,
            filename=safe_name,
            content_hash=compute_content_hash(payload),
            idempotency_key=idem_key,
            actor=actor,
        )

    def import_ledger_file(
        self,
        payload: bytes,
        *,
        filename: str,
        account_id: str,
        default_currency: str = "BRL",
        idempotency_key: str | None = None,
        actor: str = "system",
    ) -> ImportResult:
        """Ingest an internal ledger CSV file with full idempotency and audit logging."""
        safe_name = _sanitize_filename(filename)
        validated_account = validate_account_id(account_id)
        idem_key = _validate_idempotency_key(idempotency_key)

        raw_txs = parse_csv_transactions(
            payload,
            source=TransactionSource.LEDGER,
            account_id=validated_account,
            default_currency=default_currency,
        )
        return self._persist_batch(
            raw_txs=raw_txs,
            source=TransactionSource.LEDGER,
            account_id=validated_account,
            file_format=ImportFormat.CSV,
            filename=safe_name,
            content_hash=compute_content_hash(payload),
            idempotency_key=idem_key,
            actor=actor,
        )

    def import_ledger_records(
        self,
        raw_txs: Sequence[RawTransaction],
        *,
        account_id: str,
        filename: str = "api-ledger-payload.json",
        idempotency_key: str | None = None,
        actor: str = "api",
    ) -> ImportResult:
        """Ingest structured internal ledger transactions submitted via API JSON."""
        safe_name = _sanitize_filename(filename)
        validated_account = validate_account_id(account_id)
        idem_key = _validate_idempotency_key(idempotency_key)

        if not raw_txs:
            raise ValidationError("At least one ledger transaction is required.")

        canonical_items = [
            {
                "date": tx.transaction_date.isoformat(),
                "amount_cents": tx.amount_cents,
                "currency": tx.currency,
                "description": tx.description,
                "external_id": tx.external_id,
                "reference": tx.reference,
            }
            for tx in raw_txs
        ]
        canonical_bytes = json.dumps(canonical_items, sort_keys=True).encode("utf-8")
        return self._persist_batch(
            raw_txs=raw_txs,
            source=TransactionSource.LEDGER,
            account_id=validated_account,
            file_format=ImportFormat.JSON,
            filename=safe_name,
            content_hash=compute_content_hash(canonical_bytes),
            idempotency_key=idem_key,
            actor=actor,
        )

    def _persist_batch(
        self,
        *,
        raw_txs: Sequence[RawTransaction],
        source: TransactionSource,
        account_id: str,
        file_format: ImportFormat,
        filename: str,
        content_hash: str,
        idempotency_key: str | None,
        actor: str,
    ) -> ImportResult:
        # 1. Explicit Idempotency-Key check
        if idempotency_key is not None:
            existing_by_key = self._session.scalar(
                select(ImportBatch).where(ImportBatch.idempotency_key == idempotency_key)
            )
            if existing_by_key is not None:
                if (
                    existing_by_key.content_hash != content_hash
                    or existing_by_key.source != source.value
                    or existing_by_key.account_id != account_id
                ):
                    raise ConflictError(
                        "Idempotency-Key was already used with a different payload or scope."
                    )
                _record_audit(
                    self._session,
                    event_type="BATCH_DUPLICATE_SKIPPED",
                    entity_type="import_batch",
                    entity_id=str(existing_by_key.id),
                    actor=actor,
                    payload={
                        "reason": "idempotency_key_replay",
                        "idempotency_key": idempotency_key,
                        "content_hash": content_hash,
                    },
                )
                self._session.commit()
                return self._to_import_result(existing_by_key, duplicate_batch=True)

        # 2. Content-hash idempotency check for (source, account_id, content_hash)
        existing_by_hash = self._session.scalar(
            select(ImportBatch).where(
                ImportBatch.source == source.value,
                ImportBatch.account_id == account_id,
                ImportBatch.content_hash == content_hash,
            )
        )
        if existing_by_hash is not None:
            _record_audit(
                self._session,
                event_type="BATCH_DUPLICATE_SKIPPED",
                entity_type="import_batch",
                entity_id=str(existing_by_hash.id),
                actor=actor,
                payload={
                    "reason": "content_hash_match",
                    "filename": filename,
                    "content_hash": content_hash,
                },
            )
            self._session.commit()
            return self._to_import_result(existing_by_hash, duplicate_batch=True)

        normalized = normalize_transactions(raw_txs)

        # Deduplicate within the incoming file and against existing database fingerprints
        incoming_fps = {tx.fingerprint for tx in normalized}
        existing_fps: set[str] = set()
        if incoming_fps:
            rows = self._session.scalars(
                select(TransactionRecord.fingerprint).where(
                    TransactionRecord.source == source.value,
                    TransactionRecord.account_id == account_id,
                    TransactionRecord.fingerprint.in_(incoming_fps),
                )
            ).all()
            existing_fps = set(rows)

        batch = ImportBatch(
            source=source.value,
            account_id=account_id,
            file_format=file_format.value,
            filename=filename,
            content_hash=content_hash,
            idempotency_key=idempotency_key,
            total_rows=len(normalized),
            inserted_rows=0,
            skipped_duplicates=0,
            created_at=datetime.now(UTC),
        )
        self._session.add(batch)
        self._session.flush()

        seen_in_batch: set[str] = set()
        inserted = 0
        skipped = 0
        for tx in normalized:
            if tx.fingerprint in existing_fps or tx.fingerprint in seen_in_batch:
                skipped += 1
                continue
            seen_in_batch.add(tx.fingerprint)
            self._session.add(
                TransactionRecord(
                    batch_id=batch.id,
                    source=tx.source.value,
                    account_id=tx.account_id,
                    transaction_date=tx.transaction_date,
                    amount_cents=tx.amount_cents,
                    currency=tx.currency,
                    raw_description=tx.raw_description,
                    normalized_description=tx.normalized_description,
                    external_id=tx.external_id,
                    reference=tx.reference,
                    fingerprint=tx.fingerprint,
                    created_at=datetime.now(UTC),
                )
            )
            inserted += 1

        batch.inserted_rows = inserted
        batch.skipped_duplicates = skipped

        _record_audit(
            self._session,
            event_type="BATCH_IMPORTED",
            entity_type="import_batch",
            entity_id=str(batch.id),
            actor=actor,
            payload={
                "source": source.value,
                "account_id": account_id,
                "file_format": file_format.value,
                "filename": filename,
                "total_rows": len(normalized),
                "inserted_rows": inserted,
                "skipped_duplicates": skipped,
            },
        )
        self._session.commit()
        return self._to_import_result(batch, duplicate_batch=False)

    @staticmethod
    def _to_import_result(batch: ImportBatch, *, duplicate_batch: bool) -> ImportResult:
        return ImportResult(
            batch_id=batch.id,
            source=batch.source,
            account_id=batch.account_id,
            file_format=batch.file_format,
            filename=batch.filename,
            content_hash=batch.content_hash,
            duplicate_batch=duplicate_batch,
            total_rows=batch.total_rows,
            inserted_rows=batch.inserted_rows,
            skipped_duplicates=batch.skipped_duplicates,
            created_at=batch.created_at,
        )

    def run_reconciliation(
        self,
        *,
        account_id: str,
        date_from: date | None = None,
        date_to: date | None = None,
        config: MatchConfig | None = None,
        actor: str = "system",
    ) -> ReconciliationRun:
        """Run the deterministic 4-layer reconciliation engine and persist the full result."""
        validated_account = validate_account_id(account_id)
        if date_from is not None and date_to is not None and date_from > date_to:
            raise ValidationError("date_from cannot be after date_to.")

        effective_config = config or MatchConfig()

        stmt = select(TransactionRecord).where(TransactionRecord.account_id == validated_account)
        if date_from is not None:
            stmt = stmt.where(TransactionRecord.transaction_date >= date_from)
        if date_to is not None:
            stmt = stmt.where(TransactionRecord.transaction_date <= date_to)
        stmt = stmt.order_by(TransactionRecord.transaction_date.asc(), TransactionRecord.id.asc())

        records = list(self._session.scalars(stmt).all())
        bank_txs: list[EngineTransaction] = []
        ledger_txs: list[EngineTransaction] = []
        for rec in records:
            eng = EngineTransaction(
                id=rec.id,
                source=TransactionSource(rec.source),
                account_id=rec.account_id,
                transaction_date=rec.transaction_date,
                amount_cents=rec.amount_cents,
                currency=rec.currency,
                raw_description=rec.raw_description,
                normalized_description=rec.normalized_description,
                external_id=rec.external_id,
                reference=rec.reference,
            )
            if eng.source == TransactionSource.BANK:
                bank_txs.append(eng)
            else:
                ledger_txs.append(eng)

        run = ReconciliationRun(
            account_id=validated_account,
            status=RunStatus.RUNNING.value,
            date_from=date_from,
            date_to=date_to,
            config_json=json.dumps(asdict(effective_config), sort_keys=True),
            summary_json="{}",
            bank_count=len(bank_txs),
            ledger_count=len(ledger_txs),
            matched_count=0,
            discrepancy_count=0,
            created_at=datetime.now(UTC),
        )
        self._session.add(run)
        self._session.flush()

        _record_audit(
            self._session,
            event_type="RUN_STARTED",
            entity_type="reconciliation_run",
            entity_id=str(run.id),
            actor=actor,
            payload={
                "account_id": validated_account,
                "date_from": date_from.isoformat() if date_from else None,
                "date_to": date_to.isoformat() if date_to else None,
                "bank_count": len(bank_txs),
                "ledger_count": len(ledger_txs),
            },
        )

        outcome = reconcile_transactions(bank_txs, ledger_txs, config=effective_config)
        summary = build_run_summary(bank_txs, ledger_txs, outcome)

        persisted_groups: list[MatchGroup] = []
        for candidate in outcome.matches:
            group = MatchGroup(
                run_id=run.id,
                layer=candidate.layer.value,
                bank_total_cents=candidate.bank_total_cents,
                ledger_total_cents=candidate.ledger_total_cents,
                amount_diff_cents=candidate.amount_diff_cents,
                date_diff_days=candidate.date_diff_days,
                confidence=candidate.confidence,
                rationale=candidate.rationale,
                created_at=datetime.now(UTC),
            )
            self._session.add(group)
            self._session.flush()
            for tx_id in candidate.bank_tx_ids:
                self._session.add(
                    MatchGroupItem(
                        match_group_id=group.id,
                        transaction_id=tx_id,
                        side=TransactionSource.BANK.value,
                    )
                )
            for tx_id in candidate.ledger_tx_ids:
                self._session.add(
                    MatchGroupItem(
                        match_group_id=group.id,
                        transaction_id=tx_id,
                        side=TransactionSource.LEDGER.value,
                    )
                )
            persisted_groups.append(group)

        for disc in outcome.discrepancies:
            group_id = (
                persisted_groups[disc.match_index].id if disc.match_index is not None else None
            )
            self._session.add(
                Discrepancy(
                    run_id=run.id,
                    discrepancy_type=disc.discrepancy_type.value,
                    status=DiscrepancyStatus.OPEN.value,
                    source=disc.source.value if disc.source else None,
                    transaction_id=disc.transaction_id,
                    match_group_id=group_id,
                    amount_cents=disc.amount_cents,
                    currency=disc.currency,
                    details=disc.details,
                    created_at=datetime.now(UTC),
                )
            )

        run.status = RunStatus.COMPLETED.value
        run.matched_count = len(outcome.matches)
        run.discrepancy_count = len(outcome.discrepancies)
        run.summary_json = json.dumps(summary, sort_keys=True)
        run.completed_at = datetime.now(UTC)

        _record_audit(
            self._session,
            event_type="RUN_COMPLETED",
            entity_type="reconciliation_run",
            entity_id=str(run.id),
            actor=actor,
            payload=summary,
        )
        self._session.commit()
        return self.get_reconciliation_run(run.id)

    def get_reconciliation_run(self, run_id: int) -> ReconciliationRun:
        """Load a reconciliation run with all matches, items, and discrepancies."""
        stmt = (
            select(ReconciliationRun)
            .where(ReconciliationRun.id == run_id)
            .options(
                selectinload(ReconciliationRun.matches).selectinload(MatchGroup.items),
                selectinload(ReconciliationRun.discrepancies),
            )
        )
        run = self._session.scalar(stmt)
        if run is None:
            raise NotFoundError(f"Reconciliation run #{run_id} was not found.")
        return run

    def list_reconciliation_runs(
        self,
        *,
        account_id: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[ReconciliationRun], int]:
        """List reconciliation runs with total count."""
        base = select(ReconciliationRun)
        count_stmt = select(func.count(ReconciliationRun.id))
        if account_id is not None:
            validated = validate_account_id(account_id)
            base = base.where(ReconciliationRun.account_id == validated)
            count_stmt = count_stmt.where(ReconciliationRun.account_id == validated)
        total = int(self._session.scalar(count_stmt) or 0)
        items = list(
            self._session.scalars(
                base.order_by(ReconciliationRun.id.desc()).limit(limit).offset(offset)
            ).all()
        )
        return items, total

    def list_import_batches(
        self,
        *,
        account_id: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[ImportBatch], int]:
        """List import batches with total count."""
        base = select(ImportBatch)
        count_stmt = select(func.count(ImportBatch.id))
        if account_id is not None:
            validated = validate_account_id(account_id)
            base = base.where(ImportBatch.account_id == validated)
            count_stmt = count_stmt.where(ImportBatch.account_id == validated)
        total = int(self._session.scalar(count_stmt) or 0)
        items = list(
            self._session.scalars(
                base.order_by(ImportBatch.id.desc()).limit(limit).offset(offset)
            ).all()
        )
        return items, total

    def resolve_discrepancy(
        self,
        discrepancy_id: int,
        *,
        target_status: DiscrepancyStatus,
        note: str,
        actor: str = "analyst",
    ) -> Discrepancy:
        """Transition an OPEN discrepancy to RESOLVED or IGNORED and append an audit event."""
        if target_status not in {DiscrepancyStatus.RESOLVED, DiscrepancyStatus.IGNORED}:
            raise ValidationError("target_status must be RESOLVED or IGNORED.")
        cleaned_note = note.strip()
        if not cleaned_note or len(cleaned_note) > 500 or "\x00" in cleaned_note:
            raise ValidationError("resolution note must be 1-500 characters without NUL bytes.")
        cleaned_actor = actor.strip()
        if not cleaned_actor or len(cleaned_actor) > 100 or "\x00" in cleaned_actor:
            raise ValidationError("actor must be 1-100 characters without NUL bytes.")

        disc = self._session.get(Discrepancy, discrepancy_id)
        if disc is None:
            raise NotFoundError(f"Discrepancy #{discrepancy_id} was not found.")
        if disc.status != DiscrepancyStatus.OPEN.value:
            raise InvalidStateTransitionError(
                f"Discrepancy #{discrepancy_id} is already {disc.status} and cannot be modified."
            )

        disc.status = target_status.value
        disc.resolution_note = cleaned_note
        disc.resolved_by = cleaned_actor
        disc.resolved_at = datetime.now(UTC)

        _record_audit(
            self._session,
            event_type="DISCREPANCY_RESOLVED",
            entity_type="discrepancy",
            entity_id=str(disc.id),
            actor=cleaned_actor,
            payload={
                "run_id": disc.run_id,
                "new_status": target_status.value,
                "resolution_note": cleaned_note,
            },
        )
        self._session.commit()
        self._session.refresh(disc)
        return disc

    def list_audit_events(
        self,
        *,
        entity_type: str | None = None,
        event_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AuditEvent], int]:
        """Query the append-only audit trail."""
        base = select(AuditEvent)
        count_stmt = select(func.count(AuditEvent.id))
        if entity_type is not None:
            base = base.where(AuditEvent.entity_type == entity_type)
            count_stmt = count_stmt.where(AuditEvent.entity_type == entity_type)
        if event_type is not None:
            base = base.where(AuditEvent.event_type == event_type)
            count_stmt = count_stmt.where(AuditEvent.event_type == event_type)
        total = int(self._session.scalar(count_stmt) or 0)
        items = list(
            self._session.scalars(
                base.order_by(AuditEvent.id.desc()).limit(limit).offset(offset)
            ).all()
        )
        return items, total
