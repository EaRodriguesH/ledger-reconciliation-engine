"""FastAPI application factory and HTTP routes."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, File, Form, Header, Query, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from ledger_reconciliation.api.schemas import (
    DiscrepancyResolutionRequest,
    HealthResponse,
    ImportBatchResponse,
    LedgerJsonImportRequest,
    ReconciliationRequest,
)
from ledger_reconciliation.db.migrations import apply_migrations, get_applied_migrations
from ledger_reconciliation.db.session import (
    build_sqlite_url,
    create_db_engine,
    create_session_factory,
)
from ledger_reconciliation.domain import MatchConfig, RawTransaction, TransactionSource
from ledger_reconciliation.errors import (
    PayloadTooLargeError,
    ReconciliationError,
    UnsupportedFormatError,
)
from ledger_reconciliation.ingestion.csv_parser import MAX_IMPORT_BYTES
from ledger_reconciliation.money import parse_money_to_cents, validate_currency
from ledger_reconciliation.reporting import (
    render_discrepancies_csv,
    serialize_discrepancy,
    serialize_match_group,
)
from ledger_reconciliation.service import ReconciliationService


def _problem_response(
    *,
    status_code: int,
    error_type: str,
    title: str,
    detail: str,
    instance: str,
    errors: list[dict[str, Any]] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "type": error_type,
        "title": title,
        "status": status_code,
        "detail": detail,
        "instance": instance,
    }
    if errors is not None:
        body["errors"] = errors
    return JSONResponse(
        status_code=status_code,
        content=body,
        media_type="application/problem+json",
    )


async def _read_bounded_upload(upload: UploadFile) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(65_536)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_IMPORT_BYTES:
            raise PayloadTooLargeError(
                f"Uploaded file exceeds maximum allowed size of {MAX_IMPORT_BYTES} bytes."
            )
        chunks.append(chunk)
    return b"".join(chunks)


def create_app(db_url: str | None = None) -> FastAPI:
    """Create a configured FastAPI instance with managed SQLite engine and migrations."""
    resolved_url = db_url or build_sqlite_url(
        os.environ.get("LRE_DB_PATH", "ledger_reconciliation.db")
    )
    engine: Engine = create_db_engine(resolved_url)
    session_factory: sessionmaker[Session] = create_session_factory(engine)
    apply_migrations(engine)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        apply_migrations(engine)
        yield
        engine.dispose()

    application = FastAPI(
        title="Ledger Reconciliation Engine",
        version="0.1.0",
        description=(
            "Deterministic multi-layer financial reconciliation engine with "
            "CSV/OFX ingestion, idempotent re-imports, discrepancy reports, and audit trail."
        ),
        lifespan=lifespan,
    )
    application.state.engine = engine
    application.state.session_factory = session_factory

    def get_session() -> Iterator[Session]:
        with session_factory() as session:
            yield session

    @application.exception_handler(ReconciliationError)
    async def _handle_domain_error(request: Request, exc: ReconciliationError) -> JSONResponse:
        return _problem_response(
            status_code=exc.status_code,
            error_type=exc.error_type,
            title=exc.title,
            detail=exc.message,
            instance=str(request.url.path),
        )

    @application.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        sanitized = [
            {
                "loc": list(err.get("loc", ())),
                "msg": str(err.get("msg", "Invalid value")),
                "type": str(err.get("type", "validation_error")),
            }
            for err in exc.errors()
        ]
        return _problem_response(
            status_code=422,
            error_type="urn:ledger-reconciliation:error:request-validation",
            title="Request Validation Failed",
            detail="One or more request parameters failed schema validation.",
            instance=str(request.url.path),
            errors=sanitized,
        )

    @application.get("/health", response_model=HealthResponse, tags=["system"])
    def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            schema_migrations=get_applied_migrations(engine),
        )

    @application.post(
        "/api/v1/imports/bank",
        response_model=ImportBatchResponse,
        tags=["imports"],
    )
    async def import_bank(
        response: Response,
        account_id: str = Form(...),
        file_format: str = Form("auto"),
        default_currency: str = Form("BRL"),
        file: UploadFile = File(...),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        session: Session = Depends(get_session),
    ) -> ImportBatchResponse:
        payload = await _read_bounded_upload(file)
        filename = file.filename or "bank-statement.csv"
        svc = ReconciliationService(session)
        result = svc.import_bank_file(
            payload,
            filename=filename,
            account_id=account_id,
            file_format=file_format,
            default_currency=default_currency,
            idempotency_key=idempotency_key,
            actor="api",
        )
        response.status_code = 200 if result.duplicate_batch else 201
        return ImportBatchResponse(
            batch_id=result.batch_id,
            source=result.source,
            account_id=result.account_id,
            file_format=result.file_format,
            filename=result.filename,
            content_hash=result.content_hash,
            duplicate_batch=result.duplicate_batch,
            total_rows=result.total_rows,
            inserted_rows=result.inserted_rows,
            skipped_duplicates=result.skipped_duplicates,
            created_at=result.created_at,
        )

    @application.post(
        "/api/v1/imports/ledger",
        response_model=ImportBatchResponse,
        tags=["imports"],
    )
    async def import_ledger_csv(
        response: Response,
        account_id: str = Form(...),
        default_currency: str = Form("BRL"),
        file: UploadFile = File(...),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        session: Session = Depends(get_session),
    ) -> ImportBatchResponse:
        payload = await _read_bounded_upload(file)
        filename = file.filename or "internal-ledger.csv"
        svc = ReconciliationService(session)
        result = svc.import_ledger_file(
            payload,
            filename=filename,
            account_id=account_id,
            default_currency=default_currency,
            idempotency_key=idempotency_key,
            actor="api",
        )
        response.status_code = 200 if result.duplicate_batch else 201
        return ImportBatchResponse(
            batch_id=result.batch_id,
            source=result.source,
            account_id=result.account_id,
            file_format=result.file_format,
            filename=result.filename,
            content_hash=result.content_hash,
            duplicate_batch=result.duplicate_batch,
            total_rows=result.total_rows,
            inserted_rows=result.inserted_rows,
            skipped_duplicates=result.skipped_duplicates,
            created_at=result.created_at,
        )

    @application.post(
        "/api/v1/imports/ledger/json",
        response_model=ImportBatchResponse,
        tags=["imports"],
    )
    def import_ledger_json(
        body: LedgerJsonImportRequest,
        response: Response,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        session: Session = Depends(get_session),
    ) -> ImportBatchResponse:
        raw_txs = [
            RawTransaction(
                source=TransactionSource.LEDGER,
                account_id=body.account_id,
                transaction_date=item.date,
                amount_cents=parse_money_to_cents(item.amount),
                currency=validate_currency(item.currency),
                description=item.description,
                external_id=item.external_id,
                reference=item.reference,
            )
            for item in body.transactions
        ]
        svc = ReconciliationService(session)
        result = svc.import_ledger_records(
            raw_txs,
            account_id=body.account_id,
            idempotency_key=idempotency_key,
            actor="api",
        )
        response.status_code = 200 if result.duplicate_batch else 201
        return ImportBatchResponse(
            batch_id=result.batch_id,
            source=result.source,
            account_id=result.account_id,
            file_format=result.file_format,
            filename=result.filename,
            content_hash=result.content_hash,
            duplicate_batch=result.duplicate_batch,
            total_rows=result.total_rows,
            inserted_rows=result.inserted_rows,
            skipped_duplicates=result.skipped_duplicates,
            created_at=result.created_at,
        )

    @application.get("/api/v1/imports", tags=["imports"])
    def list_imports(
        account_id: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=200),
        offset: int = Query(default=0, ge=0, le=100_000),
        session: Session = Depends(get_session),
    ) -> dict[str, Any]:
        svc = ReconciliationService(session)
        items, total = svc.list_import_batches(account_id=account_id, limit=limit, offset=offset)
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": [
                {
                    "batch_id": b.id,
                    "source": b.source,
                    "account_id": b.account_id,
                    "file_format": b.file_format,
                    "filename": b.filename,
                    "content_hash": b.content_hash,
                    "total_rows": b.total_rows,
                    "inserted_rows": b.inserted_rows,
                    "skipped_duplicates": b.skipped_duplicates,
                    "created_at": b.created_at.isoformat(),
                }
                for b in items
            ],
        }

    @application.post("/api/v1/reconciliations", status_code=201, tags=["reconciliations"])
    def trigger_reconciliation(
        body: ReconciliationRequest,
        session: Session = Depends(get_session),
    ) -> dict[str, Any]:
        svc = ReconciliationService(session)
        cfg = MatchConfig(
            date_tolerance_days=body.config.date_tolerance_days,
            similarity_date_tolerance_days=body.config.similarity_date_tolerance_days,
            amount_tolerance_cents=body.config.amount_tolerance_cents,
            min_description_similarity=body.config.min_description_similarity,
            group_date_tolerance_days=body.config.group_date_tolerance_days,
            max_group_size=body.config.max_group_size,
            max_group_candidates=body.config.max_group_candidates,
            max_group_combinations=body.config.max_group_combinations,
        )
        run = svc.run_reconciliation(
            account_id=body.account_id,
            date_from=body.date_from,
            date_to=body.date_to,
            config=cfg,
            actor="api",
        )
        return _serialize_run_detail(run)

    @application.get("/api/v1/reconciliations", tags=["reconciliations"])
    def list_reconciliations(
        account_id: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=200),
        offset: int = Query(default=0, ge=0, le=100_000),
        session: Session = Depends(get_session),
    ) -> dict[str, Any]:
        svc = ReconciliationService(session)
        runs, total = svc.list_reconciliation_runs(
            account_id=account_id, limit=limit, offset=offset
        )
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": [
                {
                    "id": r.id,
                    "account_id": r.account_id,
                    "status": r.status,
                    "date_from": r.date_from.isoformat() if r.date_from else None,
                    "date_to": r.date_to.isoformat() if r.date_to else None,
                    "summary": json.loads(r.summary_json),
                    "created_at": r.created_at.isoformat(),
                    "completed_at": r.completed_at.isoformat() if r.completed_at else None,
                }
                for r in runs
            ],
        }

    @application.get("/api/v1/reconciliations/{run_id}", tags=["reconciliations"])
    def get_reconciliation(
        run_id: int,
        session: Session = Depends(get_session),
    ) -> dict[str, Any]:
        svc = ReconciliationService(session)
        run = svc.get_reconciliation_run(run_id)
        return _serialize_run_detail(run)

    @application.get("/api/v1/reconciliations/{run_id}/report", tags=["reconciliations"])
    def get_reconciliation_report(
        run_id: int,
        report_format: str = Query(default="json", alias="format"),
        session: Session = Depends(get_session),
    ) -> Response:
        svc = ReconciliationService(session)
        run = svc.get_reconciliation_run(run_id)
        fmt = report_format.strip().lower()
        if fmt == "json":
            return JSONResponse(content=_serialize_run_detail(run))
        if fmt == "csv":
            csv_text = render_discrepancies_csv(run, list(run.discrepancies))
            return PlainTextResponse(
                content=csv_text,
                media_type="text/csv; charset=utf-8",
                headers={
                    "Content-Disposition": (
                        f'attachment; filename="reconciliation-run-{run.id}-discrepancies.csv"'
                    )
                },
            )
        raise UnsupportedFormatError(
            f"Unsupported report format {report_format!r}. Supported: json, csv."
        )

    @application.patch("/api/v1/discrepancies/{discrepancy_id}", tags=["discrepancies"])
    def resolve_discrepancy(
        discrepancy_id: int,
        body: DiscrepancyResolutionRequest,
        session: Session = Depends(get_session),
    ) -> dict[str, Any]:
        svc = ReconciliationService(session)
        updated = svc.resolve_discrepancy(
            discrepancy_id,
            target_status=body.to_status_enum(),
            note=body.note,
            actor=body.actor,
        )
        return serialize_discrepancy(updated)

    @application.get("/api/v1/audit", tags=["audit"])
    def list_audit(
        entity_type: str | None = Query(default=None),
        event_type: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0, le=100_000),
        session: Session = Depends(get_session),
    ) -> dict[str, Any]:
        svc = ReconciliationService(session)
        events, total = svc.list_audit_events(
            entity_type=entity_type,
            event_type=event_type,
            limit=limit,
            offset=offset,
        )
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": [
                {
                    "id": e.id,
                    "event_type": e.event_type,
                    "entity_type": e.entity_type,
                    "entity_id": e.entity_id,
                    "actor": e.actor,
                    "payload": json.loads(e.payload_json),
                    "created_at": e.created_at.isoformat(),
                }
                for e in events
            ],
        }

    return application


def _serialize_run_detail(run: Any) -> dict[str, Any]:
    return {
        "id": run.id,
        "account_id": run.account_id,
        "status": run.status,
        "date_from": run.date_from.isoformat() if run.date_from else None,
        "date_to": run.date_to.isoformat() if run.date_to else None,
        "config": json.loads(run.config_json),
        "summary": json.loads(run.summary_json),
        "matches": [serialize_match_group(m) for m in run.matches],
        "discrepancies": [serialize_discrepancy(d) for d in run.discrepancies],
        "created_at": run.created_at.isoformat(),
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
    }
