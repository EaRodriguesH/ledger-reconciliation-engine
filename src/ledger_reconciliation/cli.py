"""Typer CLI for the Ledger Reconciliation Engine."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Annotated

import typer
import uvicorn
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from ledger_reconciliation.api.app import create_app
from ledger_reconciliation.db.migrations import apply_migrations, get_applied_migrations
from ledger_reconciliation.db.session import (
    build_sqlite_url,
    create_db_engine,
    create_session_factory,
)
from ledger_reconciliation.domain import DiscrepancyStatus, MatchConfig
from ledger_reconciliation.errors import ReconciliationError
from ledger_reconciliation.reporting import (
    render_discrepancies_csv,
    serialize_discrepancy,
    serialize_match_group,
)
from ledger_reconciliation.service import ReconciliationService

app = typer.Typer(
    name="lre",
    help="Ledger Reconciliation Engine CLI — ingest, reconcile, audit, and export reports.",
    no_args_is_help=True,
)

DbOption = Annotated[
    str,
    typer.Option(
        "--db",
        envvar="LRE_DB_PATH",
        help="Path to the SQLite database file.",
    ),
]


def _parse_optional_date(raw: str | None) -> date | None:
    if raw is None:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        typer.echo(f"Error: invalid ISO date {raw!r} (expected YYYY-MM-DD).", err=True)
        raise typer.Exit(code=1) from exc


def _open_service(db: str) -> tuple[ReconciliationService, tuple[Session, Engine]]:
    engine = create_db_engine(build_sqlite_url(db))
    apply_migrations(engine)
    factory = create_session_factory(engine)
    session = factory()
    return ReconciliationService(session), (session, engine)


def _close_resources(resources: tuple[Session, Engine]) -> None:
    session, engine = resources
    session.close()
    engine.dispose()


@app.command("init-db")
def init_db(db: DbOption = "ledger_reconciliation.db") -> None:
    """Initialize the SQLite database and apply pending schema migrations."""
    engine = create_db_engine(build_sqlite_url(db))
    try:
        newly_applied = apply_migrations(engine)
        all_applied = get_applied_migrations(engine)
        typer.echo(
            json.dumps(
                {
                    "db": db,
                    "newly_applied": newly_applied,
                    "applied_migrations": all_applied,
                },
                indent=2,
            )
        )
    finally:
        engine.dispose()


@app.command("import-bank")
def import_bank(
    file_path: Annotated[Path, typer.Argument(exists=True, readable=True, dir_okay=False)],
    account: Annotated[str, typer.Option("--account", "-a", help="Target account ID.")],
    file_format: Annotated[
        str, typer.Option("--format", "-f", help="Input format: auto, csv, or ofx.")
    ] = "auto",
    currency: Annotated[
        str, typer.Option("--currency", "-c", help="Default ISO currency.")
    ] = "BRL",
    idempotency_key: Annotated[
        str | None, typer.Option("--idempotency-key", help="Optional idempotency key.")
    ] = None,
    db: DbOption = "ledger_reconciliation.db",
) -> None:
    """Import a bank statement (CSV or OFX) idempotently."""
    svc, resources = _open_service(db)
    try:
        payload = file_path.read_bytes()
        res = svc.import_bank_file(
            payload,
            filename=file_path.name,
            account_id=account,
            file_format=file_format,
            default_currency=currency,
            idempotency_key=idempotency_key,
            actor="cli",
        )
        typer.echo(
            json.dumps(
                {
                    "batch_id": res.batch_id,
                    "source": res.source,
                    "account_id": res.account_id,
                    "file_format": res.file_format,
                    "duplicate_batch": res.duplicate_batch,
                    "total_rows": res.total_rows,
                    "inserted_rows": res.inserted_rows,
                    "skipped_duplicates": res.skipped_duplicates,
                },
                indent=2,
            )
        )
    except ReconciliationError as exc:
        typer.echo(f"Error [{exc.title}]: {exc.message}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        _close_resources(resources)


@app.command("import-ledger")
def import_ledger(
    file_path: Annotated[Path, typer.Argument(exists=True, readable=True, dir_okay=False)],
    account: Annotated[str, typer.Option("--account", "-a", help="Target account ID.")],
    currency: Annotated[
        str, typer.Option("--currency", "-c", help="Default ISO currency.")
    ] = "BRL",
    idempotency_key: Annotated[
        str | None, typer.Option("--idempotency-key", help="Optional idempotency key.")
    ] = None,
    db: DbOption = "ledger_reconciliation.db",
) -> None:
    """Import internal ledger entries from a CSV file idempotently."""
    svc, resources = _open_service(db)
    try:
        payload = file_path.read_bytes()
        res = svc.import_ledger_file(
            payload,
            filename=file_path.name,
            account_id=account,
            default_currency=currency,
            idempotency_key=idempotency_key,
            actor="cli",
        )
        typer.echo(
            json.dumps(
                {
                    "batch_id": res.batch_id,
                    "source": res.source,
                    "account_id": res.account_id,
                    "file_format": res.file_format,
                    "duplicate_batch": res.duplicate_batch,
                    "total_rows": res.total_rows,
                    "inserted_rows": res.inserted_rows,
                    "skipped_duplicates": res.skipped_duplicates,
                },
                indent=2,
            )
        )
    except ReconciliationError as exc:
        typer.echo(f"Error [{exc.title}]: {exc.message}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        _close_resources(resources)


@app.command("reconcile")
def reconcile(
    account: Annotated[str, typer.Option("--account", "-a", help="Target account ID.")],
    date_from: Annotated[
        str | None, typer.Option("--date-from", help="Start date YYYY-MM-DD.")
    ] = None,
    date_to: Annotated[str | None, typer.Option("--date-to", help="End date YYYY-MM-DD.")] = None,
    date_tolerance: Annotated[
        int, typer.Option("--date-tolerance", help="Max days for layer 2.")
    ] = 2,
    amount_tolerance: Annotated[
        int, typer.Option("--amount-tolerance", help="Max cents diff for similarity layer.")
    ] = 0,
    min_similarity: Annotated[
        float, typer.Option("--min-similarity", help="Minimum similarity [0.0..1.0].")
    ] = 0.65,
    max_group_size: Annotated[
        int, typer.Option("--max-group-size", help="Max transactions per grouped match.")
    ] = 5,
    db: DbOption = "ledger_reconciliation.db",
) -> None:
    """Run the 4-layer reconciliation engine for an account."""
    parsed_from = _parse_optional_date(date_from)
    parsed_to = _parse_optional_date(date_to)
    svc, resources = _open_service(db)
    try:
        try:
            cfg = MatchConfig(
                date_tolerance_days=date_tolerance,
                amount_tolerance_cents=amount_tolerance,
                min_description_similarity=min_similarity,
                max_group_size=max_group_size,
            )
        except ValueError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1) from exc

        run = svc.run_reconciliation(
            account_id=account,
            date_from=parsed_from,
            date_to=parsed_to,
            config=cfg,
            actor="cli",
        )
        typer.echo(
            json.dumps(
                {
                    "run_id": run.id,
                    "account_id": run.account_id,
                    "status": run.status,
                    "summary": json.loads(run.summary_json),
                },
                indent=2,
            )
        )
    except ReconciliationError as exc:
        typer.echo(f"Error [{exc.title}]: {exc.message}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        _close_resources(resources)


@app.command("report")
def report(
    run_id: Annotated[int, typer.Argument(help="Reconciliation run ID.")],
    report_format: Annotated[
        str, typer.Option("--format", "-f", help="Output format: json, csv, or summary.")
    ] = "summary",
    output: Annotated[
        Path | None, typer.Option("--output", "-o", help="Optional output file path.")
    ] = None,
    db: DbOption = "ledger_reconciliation.db",
) -> None:
    """Display or export a reconciliation run report."""
    svc, resources = _open_service(db)
    try:
        run = svc.get_reconciliation_run(run_id)
        fmt = report_format.strip().lower()
        if fmt == "csv":
            rendered = render_discrepancies_csv(run, list(run.discrepancies))
        elif fmt == "json":
            rendered = json.dumps(
                {
                    "run_id": run.id,
                    "account_id": run.account_id,
                    "status": run.status,
                    "summary": json.loads(run.summary_json),
                    "matches": [serialize_match_group(m) for m in run.matches],
                    "discrepancies": [serialize_discrepancy(d) for d in run.discrepancies],
                },
                indent=2,
            )
        elif fmt == "summary":
            summary = json.loads(run.summary_json)
            bank_line = f"{summary['bank_count']} (total {summary['bank_total']})"
            ledger_line = f"{summary['ledger_count']} (total {summary['ledger_total']})"
            lines = [
                f"Reconciliation Run #{run.id} ({run.account_id}) - {run.status}",
                f"  Bank transactions:   {bank_line}",
                f"  Ledger transactions: {ledger_line}",
                f"  Net difference:      {summary['net_difference']}",
                f"  Match rate:          {summary['match_rate_pct']}%",
                f"  Matches by layer:    {summary['matches_by_layer']}",
                f"  Discrepancies:       {summary['discrepancies_by_type']}",
            ]
            rendered = "\n".join(lines)
        else:
            typer.echo(f"Error: unsupported format {report_format!r}.", err=True)
            raise typer.Exit(code=1)

        if output is not None:
            output.write_text(rendered, encoding="utf-8")
            typer.echo(f"Report written to {output}")
        else:
            typer.echo(rendered)
    except ReconciliationError as exc:
        typer.echo(f"Error [{exc.title}]: {exc.message}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        _close_resources(resources)


@app.command("resolve")
def resolve(
    discrepancy_id: Annotated[int, typer.Argument(help="Discrepancy ID.")],
    status: Annotated[str, typer.Option("--status", "-s", help="RESOLVED or IGNORED.")],
    note: Annotated[str, typer.Option("--note", "-n", help="Resolution explanation.")],
    actor: Annotated[str, typer.Option("--actor", help="Analyst identifier.")] = "cli-analyst",
    db: DbOption = "ledger_reconciliation.db",
) -> None:
    """Resolve or ignore an open discrepancy with an audit note."""
    svc, resources = _open_service(db)
    try:
        try:
            target = DiscrepancyStatus(status.strip().upper())
        except ValueError as exc:
            typer.echo("Error: status must be RESOLVED or IGNORED.", err=True)
            raise typer.Exit(code=1) from exc
        disc = svc.resolve_discrepancy(
            discrepancy_id,
            target_status=target,
            note=note,
            actor=actor,
        )
        typer.echo(json.dumps(serialize_discrepancy(disc), indent=2))
    except ReconciliationError as exc:
        typer.echo(f"Error [{exc.title}]: {exc.message}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        _close_resources(resources)


@app.command("audit")
def audit(
    entity_type: Annotated[str | None, typer.Option("--entity-type")] = None,
    event_type: Annotated[str | None, typer.Option("--event-type")] = None,
    limit: Annotated[int, typer.Option("--limit")] = 20,
    db: DbOption = "ledger_reconciliation.db",
) -> None:
    """List recent audit trail events."""
    svc, resources = _open_service(db)
    try:
        events, total = svc.list_audit_events(
            entity_type=entity_type, event_type=event_type, limit=limit
        )
        typer.echo(
            json.dumps(
                {
                    "total": total,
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
                },
                indent=2,
            )
        )
    finally:
        _close_resources(resources)


@app.command("serve")
def serve(
    host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port")] = 8000,
    db: DbOption = "ledger_reconciliation.db",
) -> None:
    """Start the FastAPI HTTP server."""
    fastapi_app = create_app(build_sqlite_url(db))
    uvicorn.run(fastapi_app, host=host, port=port)


if __name__ == "__main__":
    app()
