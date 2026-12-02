"""Simple versioned SQL migration runner backed by schema_migrations."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import Engine, text


@dataclass(frozen=True, slots=True)
class Migration:
    """Single ordered schema migration."""

    version: str
    description: str
    statements: tuple[str, ...]


MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version="0001",
        description="Initial schema for batches, transactions, runs, matches, discrepancies, audit",
        statements=(
            """
            CREATE TABLE IF NOT EXISTS import_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source VARCHAR(16) NOT NULL,
                account_id VARCHAR(64) NOT NULL,
                file_format VARCHAR(16) NOT NULL,
                filename VARCHAR(255) NOT NULL,
                content_hash VARCHAR(64) NOT NULL,
                idempotency_key VARCHAR(128),
                total_rows INTEGER NOT NULL DEFAULT 0,
                inserted_rows INTEGER NOT NULL DEFAULT 0,
                skipped_duplicates INTEGER NOT NULL DEFAULT 0,
                created_at DATETIME NOT NULL,
                CONSTRAINT uq_batch_source_acct_hash UNIQUE (source, account_id, content_hash),
                CONSTRAINT uq_batch_idempotency_key UNIQUE (idempotency_key)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id INTEGER NOT NULL REFERENCES import_batches(id) ON DELETE CASCADE,
                source VARCHAR(16) NOT NULL,
                account_id VARCHAR(64) NOT NULL,
                transaction_date DATE NOT NULL,
                amount_cents INTEGER NOT NULL,
                currency VARCHAR(3) NOT NULL,
                raw_description VARCHAR(500) NOT NULL,
                normalized_description VARCHAR(500) NOT NULL,
                external_id VARCHAR(128),
                reference VARCHAR(128),
                fingerprint VARCHAR(64) NOT NULL,
                created_at DATETIME NOT NULL,
                CONSTRAINT uq_tx_source_account_fingerprint
                    UNIQUE (source, account_id, fingerprint)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_tx_account_source_date
                ON transactions (account_id, source, transaction_date)
            """,
            """
            CREATE TABLE IF NOT EXISTS reconciliation_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id VARCHAR(64) NOT NULL,
                status VARCHAR(16) NOT NULL,
                date_from DATE,
                date_to DATE,
                config_json TEXT NOT NULL,
                summary_json TEXT NOT NULL,
                bank_count INTEGER NOT NULL DEFAULT 0,
                ledger_count INTEGER NOT NULL DEFAULT 0,
                matched_count INTEGER NOT NULL DEFAULT 0,
                discrepancy_count INTEGER NOT NULL DEFAULT 0,
                created_at DATETIME NOT NULL,
                completed_at DATETIME
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_runs_account_created
                ON reconciliation_runs (account_id, created_at)
            """,
            """
            CREATE TABLE IF NOT EXISTS match_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL REFERENCES reconciliation_runs(id) ON DELETE CASCADE,
                layer VARCHAR(32) NOT NULL,
                bank_total_cents INTEGER NOT NULL,
                ledger_total_cents INTEGER NOT NULL,
                amount_diff_cents INTEGER NOT NULL,
                date_diff_days INTEGER NOT NULL,
                confidence FLOAT NOT NULL,
                rationale VARCHAR(500) NOT NULL,
                created_at DATETIME NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_match_groups_run
                ON match_groups (run_id)
            """,
            """
            CREATE TABLE IF NOT EXISTS match_group_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_group_id INTEGER NOT NULL REFERENCES match_groups(id) ON DELETE CASCADE,
                transaction_id INTEGER NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
                side VARCHAR(16) NOT NULL,
                CONSTRAINT uq_match_item_group_tx UNIQUE (match_group_id, transaction_id)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_match_items_tx
                ON match_group_items (transaction_id)
            """,
            """
            CREATE TABLE IF NOT EXISTS discrepancies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL REFERENCES reconciliation_runs(id) ON DELETE CASCADE,
                discrepancy_type VARCHAR(32) NOT NULL,
                status VARCHAR(16) NOT NULL DEFAULT 'OPEN',
                source VARCHAR(16),
                transaction_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
                match_group_id INTEGER REFERENCES match_groups(id) ON DELETE SET NULL,
                amount_cents INTEGER NOT NULL,
                currency VARCHAR(3) NOT NULL,
                details VARCHAR(500) NOT NULL,
                resolution_note VARCHAR(500),
                resolved_by VARCHAR(100),
                resolved_at DATETIME,
                created_at DATETIME NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_discrepancies_run_status
                ON discrepancies (run_id, status)
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_discrepancies_type
                ON discrepancies (discrepancy_type)
            """,
            """
            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type VARCHAR(64) NOT NULL,
                entity_type VARCHAR(32) NOT NULL,
                entity_id VARCHAR(64) NOT NULL,
                actor VARCHAR(100) NOT NULL DEFAULT 'system',
                payload_json TEXT NOT NULL,
                created_at DATETIME NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS ix_audit_entity_created
                ON audit_events (entity_type, entity_id, created_at)
            """,
        ),
    ),
    Migration(
        version="0002",
        description="Add lookup index on audit_events.event_type for fast operational filtering",
        statements=(
            """
            CREATE INDEX IF NOT EXISTS ix_audit_event_type_created
                ON audit_events (event_type, created_at)
            """,
        ),
    ),
)


def _ensure_migrations_table(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version VARCHAR(32) PRIMARY KEY,
                    description VARCHAR(255) NOT NULL,
                    applied_at DATETIME NOT NULL
                )
                """
            )
        )


def get_applied_migrations(engine: Engine) -> list[str]:
    """Return sorted list of migration versions already applied."""
    _ensure_migrations_table(engine)
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT version FROM schema_migrations ORDER BY version ASC")
        ).fetchall()
    return [str(row[0]) for row in rows]


def apply_migrations(engine: Engine) -> list[str]:
    """Apply all pending migrations atomically and return newly applied versions."""
    _ensure_migrations_table(engine)
    applied = set(get_applied_migrations(engine))
    newly_applied: list[str] = []

    for migration in MIGRATIONS:
        if migration.version in applied:
            continue
        now_iso = datetime.now(UTC).isoformat()
        with engine.begin() as conn:
            for stmt in migration.statements:
                conn.execute(text(stmt))
            conn.execute(
                text(
                    """
                    INSERT INTO schema_migrations (version, description, applied_at)
                    VALUES (:version, :description, :applied_at)
                    """
                ),
                {
                    "version": migration.version,
                    "description": migration.description,
                    "applied_at": now_iso,
                },
            )
            conn.execute(
                text(
                    """
                    INSERT INTO audit_events (
                        event_type, entity_type, entity_id, actor, payload_json, created_at
                    )
                    VALUES (
                        'SCHEMA_MIGRATED', 'schema', :version, 'system', :payload_json, :created_at
                    )
                    """
                ),
                {
                    "version": migration.version,
                    "payload_json": json.dumps(
                        {"version": migration.version, "description": migration.description}
                    ),
                    "created_at": now_iso,
                },
            )
        newly_applied.append(migration.version)

    return newly_applied
