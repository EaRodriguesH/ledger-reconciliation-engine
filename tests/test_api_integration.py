"""End-to-end integration tests for the FastAPI HTTP API."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from ledger_reconciliation.api.app import create_app
from ledger_reconciliation.db.session import build_sqlite_url


def _make_client(tmp_path: Path) -> TestClient:
    db_url = build_sqlite_url(tmp_path / "api_test.db")
    app = create_app(db_url=db_url)
    return TestClient(app)


def test_full_api_workflow_idempotency_reports_and_audit(tmp_path: Path) -> None:
    bank_csv = (
        b"date,amount,currency,description,external_id,reference\n"
        b"2026-05-10,1200.00,BRL,PIX REC Cliente Omega,BK-1,INV-1\n"
        b"2026-05-11,-99.90,BRL,=CMD|' /C calc'!A0,BK-2,\n"
    )

    ledger_csv = (
        b"date,amount,currency,description,external_id,reference\n"
        b"2026-05-10,1200.00,BRL,Cliente Omega Fatura 1,BK-1,INV-1\n"
        b"2026-05-12,350.00,BRL,Venda Pendente 99,LG-99,\n"
    )

    with _make_client(tmp_path) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert "0001" in health.json()["schema_migrations"]

        # First bank import -> 201 Created
        r1 = client.post(
            "/api/v1/imports/bank",
            data={"account_id": "acct-api", "file_format": "csv", "default_currency": "BRL"},
            files={"file": ("bank.csv", bank_csv, "text/csv")},
            headers={"Idempotency-Key": "bank-key-1"},
        )
        assert r1.status_code == 201
        b1 = r1.json()
        assert b1["duplicate_batch"] is False
        assert b1["inserted_rows"] == 2

        # Exact replay with same Idempotency-Key -> 200 OK
        r2 = client.post(
            "/api/v1/imports/bank",
            data={"account_id": "acct-api", "file_format": "csv", "default_currency": "BRL"},
            files={"file": ("bank.csv", bank_csv, "text/csv")},
            headers={"Idempotency-Key": "bank-key-1"},
        )
        assert r2.status_code == 200
        assert r2.json()["duplicate_batch"] is True
        assert r2.json()["batch_id"] == b1["batch_id"]

        # Same Idempotency-Key with DIFFERENT payload -> 409 Conflict
        r_conflict = client.post(
            "/api/v1/imports/bank",
            data={"account_id": "acct-api", "file_format": "csv", "default_currency": "BRL"},
            files={
                "file": (
                    "bank2.csv",
                    b"date,amount,description\n2026-05-15,10.00,Different\n",
                    "text/csv",
                )
            },
            headers={"Idempotency-Key": "bank-key-1"},
        )
        assert r_conflict.status_code == 409
        assert r_conflict.headers["content-type"].startswith("application/problem+json")

        # Import ledger CSV
        rl = client.post(
            "/api/v1/imports/ledger",
            data={"account_id": "acct-api", "default_currency": "BRL"},
            files={"file": ("ledger.csv", ledger_csv, "text/csv")},
        )
        assert rl.status_code == 201
        assert rl.json()["inserted_rows"] == 2

        # Trigger reconciliation
        rec = client.post(
            "/api/v1/reconciliations",
            json={"account_id": "acct-api"},
        )
        assert rec.status_code == 201
        run_data = rec.json()
        run_id = run_data["id"]
        assert run_data["summary"]["match_group_count"] == 1
        assert run_data["summary"]["discrepancy_count"] == 2

        # CSV report must neutralize formula injection (=CMD...)
        csv_resp = client.get(f"/api/v1/reconciliations/{run_id}/report?format=csv")
        assert csv_resp.status_code == 200
        assert "text/csv" in csv_resp.headers["content-type"]
        assert "Unmatched bank transaction" in csv_resp.text
        assert "\r" not in csv_resp.text

        # Resolve first discrepancy
        disc_id = run_data["discrepancies"][0]["id"]
        resolved = client.patch(
            f"/api/v1/discrepancies/{disc_id}",
            json={
                "status": "RESOLVED",
                "note": "Confirmed bank fee posted next cycle",
                "actor": "qa",
            },
        )
        assert resolved.status_code == 200
        assert resolved.json()["status"] == "RESOLVED"

        # Resolving again -> 409 Conflict
        resolved_again = client.patch(
            f"/api/v1/discrepancies/{disc_id}",
            json={"status": "IGNORED", "note": "Second attempt"},
        )
        assert resolved_again.status_code == 409

        # Audit trail captures imports, run, and resolution
        audit = client.get("/api/v1/audit?limit=50")
        assert audit.status_code == 200
        event_types = {item["event_type"] for item in audit.json()["items"]}
        assert {
            "BATCH_IMPORTED",
            "BATCH_DUPLICATE_SKIPPED",
            "RUN_STARTED",
            "RUN_COMPLETED",
            "DISCREPANCY_RESOLVED",
        }.issubset(event_types)


def test_api_validation_errors_and_json_ledger_import(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        # Float amount rejected -> 422
        bad_float = client.post(
            "/api/v1/imports/ledger/json",
            json={
                "account_id": "acct-json",
                "transactions": [
                    {"date": "2026-05-10", "amount": 10.55, "description": "Float rejected"}
                ],
            },
        )
        assert bad_float.status_code == 422

        # Valid JSON ledger import -> 201
        ok_json = client.post(
            "/api/v1/imports/ledger/json",
            json={
                "account_id": "acct-json",
                "transactions": [
                    {
                        "date": "2026-05-10",
                        "amount": "250.00",
                        "currency": "BRL",
                        "description": "Assinatura Mensal",
                        "external_id": "SUB-1",
                    }
                ],
            },
        )
        assert ok_json.status_code == 201
        assert ok_json.json()["inserted_rows"] == 1

        # Path traversal filename -> 400
        traversal = client.post(
            "/api/v1/imports/bank",
            data={"account_id": "acct-json", "file_format": "csv"},
            files={"file": ("../../evil.csv", b"date,amount,description\n2026-05-10,1.00,A\n")},
        )
        assert traversal.status_code == 400

        # Unsupported format -> 415
        bad_fmt = client.post(
            "/api/v1/imports/bank",
            data={"account_id": "acct-json", "file_format": "auto"},
            files={"file": ("statement.txt", b"hello")},
        )
        assert bad_fmt.status_code == 415

        # Missing reconciliation run -> 404
        missing = client.get("/api/v1/reconciliations/99999")
        assert missing.status_code == 404

        # Oversized grouping parameters rejected -> 422
        bad_group = client.post(
            "/api/v1/reconciliations",
            json={
                "account_id": "acct-json",
                "config": {"max_group_size": 10, "max_group_candidates": 100},
            },
        )
        assert bad_group.status_code == 422

        # List endpoints
        assert client.get("/api/v1/imports?account_id=acct-json").json()["total"] == 1
        assert client.get("/api/v1/reconciliations?account_id=acct-json").json()["total"] == 0
