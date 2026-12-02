"""Tests for the Typer CLI, database migrations, and formula-safe CSV export."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from ledger_reconciliation.cli import app
from ledger_reconciliation.db.migrations import apply_migrations, get_applied_migrations
from ledger_reconciliation.db.session import build_sqlite_url, create_db_engine
from ledger_reconciliation.reporting import sanitize_csv_cell

runner = CliRunner()


def test_migrations_are_idempotent(tmp_path: Path) -> None:
    engine = create_db_engine(build_sqlite_url(tmp_path / "mig.db"))
    try:
        first = apply_migrations(engine)
        second = apply_migrations(engine)
        assert first == ["0001", "0002"]
        assert second == []
        assert get_applied_migrations(engine) == ["0001", "0002"]
    finally:
        engine.dispose()


def test_sanitize_csv_cell_neutralizes_formulas() -> None:
    assert sanitize_csv_cell("=SUM(A1:A2)") == "'=SUM(A1:A2)"
    assert sanitize_csv_cell("+1+1") == "'+1+1"
    assert sanitize_csv_cell("-cmd") == "'-cmd"
    assert sanitize_csv_cell("@risk") == "'@risk"
    assert sanitize_csv_cell("normal text\r\nline2") == "normal text  line2"


def test_cli_end_to_end(tmp_path: Path) -> None:
    db_file = tmp_path / "cli.db"
    bank_file = tmp_path / "bank.csv"
    ledger_file = tmp_path / "ledger.csv"
    report_csv = tmp_path / "report.csv"

    bank_file.write_text(
        "date,amount,currency,description,external_id\n"
        "2026-05-10,500.00,BRL,PIX REC Cliente A,EXT-1\n"
        "2026-05-11,-25.00,BRL,Tarifa Mensal,EXT-2\n",
        encoding="utf-8",
    )
    ledger_file.write_text(
        "date,amount,currency,description,external_id\n2026-05-10,500.00,BRL,Cliente A,EXT-1\n",
        encoding="utf-8",
    )

    res_init = runner.invoke(app, ["init-db", "--db", str(db_file)])
    assert res_init.exit_code == 0

    res_bank = runner.invoke(
        app, ["import-bank", str(bank_file), "--account", "acct-cli", "--db", str(db_file)]
    )
    assert res_bank.exit_code == 0
    assert json.loads(res_bank.stdout)["inserted_rows"] == 2

    # Reimport bank -> duplicate_batch=True
    res_bank_dup = runner.invoke(
        app, ["import-bank", str(bank_file), "--account", "acct-cli", "--db", str(db_file)]
    )
    assert res_bank_dup.exit_code == 0
    assert json.loads(res_bank_dup.stdout)["duplicate_batch"] is True

    res_ledger = runner.invoke(
        app, ["import-ledger", str(ledger_file), "--account", "acct-cli", "--db", str(db_file)]
    )
    assert res_ledger.exit_code == 0

    res_rec = runner.invoke(app, ["reconcile", "--account", "acct-cli", "--db", str(db_file)])
    assert res_rec.exit_code == 0
    run_payload = json.loads(res_rec.stdout)
    run_id = run_payload["run_id"]
    assert run_payload["summary"]["match_group_count"] == 1
    assert run_payload["summary"]["discrepancy_count"] == 1

    res_rep_summary = runner.invoke(
        app, ["report", str(run_id), "--format", "summary", "--db", str(db_file)]
    )
    assert res_rep_summary.exit_code == 0
    assert "Reconciliation Run #1" in res_rep_summary.stdout

    res_rep_csv = runner.invoke(
        app,
        [
            "report",
            str(run_id),
            "--format",
            "csv",
            "--output",
            str(report_csv),
            "--db",
            str(db_file),
        ],
    )
    assert res_rep_csv.exit_code == 0
    assert report_csv.exists()
    assert "MISSING_IN_LEDGER" in report_csv.read_text(encoding="utf-8")

    res_resolve = runner.invoke(
        app,
        [
            "resolve",
            "1",
            "--status",
            "RESOLVED",
            "--note",
            "Bank fee booked in accounting",
            "--db",
            str(db_file),
        ],
    )
    assert res_resolve.exit_code == 0
    assert json.loads(res_resolve.stdout)["status"] == "RESOLVED"

    res_audit = runner.invoke(app, ["audit", "--db", str(db_file)])
    assert res_audit.exit_code == 0
    assert json.loads(res_audit.stdout)["total"] >= 5

    # Error exit code on missing run
    res_err = runner.invoke(app, ["report", "999", "--db", str(db_file)])
    assert res_err.exit_code == 1
