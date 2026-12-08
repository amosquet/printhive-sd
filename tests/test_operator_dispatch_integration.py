"""Exercise the operator/edge contract against a frontend-migrated database."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import printer_gateway
from backend.db import open_db
from backend.submissions import create_app


@pytest.mark.parametrize("upgrade_from_printer_migration", [False, True])
def test_pending_pre_sliced_plate_is_hidden_from_edge_and_gateway(
    tmp_path, monkeypatch, upgrade_from_printer_migration
):
    bun = shutil.which("bun")
    frontend = Path(__file__).resolve().parents[1] / "frontend"
    if not bun or not (frontend / "node_modules" / "drizzle-orm").exists():
        pytest.skip("Requires Bun and installed frontend dependencies")

    db_url = f"file:{tmp_path / 'cross-stack.db'}"
    prior_migrations = ""
    if upgrade_from_printer_migration:
        prior = tmp_path / "printer-migrations"
        shutil.copytree(frontend / "drizzle", prior)
        journal_file = prior / "meta" / "_journal.json"
        journal = json.loads(journal_file.read_text())
        journal["entries"] = [
            entry for entry in journal["entries"] if entry["tag"] != "0004_print_approval"
        ]
        journal_file.write_text(json.dumps(journal))
        prior_migrations = str(prior)
    subprocess.run(
        [
            bun, "-e",
            """
            import { migrate } from "drizzle-orm/libsql/migrator";
            import { createDb } from "./src/db";
            const { db, client } = createDb({ url: process.env.PRINTHIVE_TEST_DB });
            const prior = process.env.PRINTHIVE_TEST_PRIOR_MIGRATIONS;
            if (prior) await migrate(db, { migrationsFolder: prior });
            await migrate(db, { migrationsFolder: "./drizzle" });
            client.close();
            """,
        ],
        cwd=frontend,
        env={
            **os.environ, "PRINTHIVE_TEST_DB": db_url,
            "PRINTHIVE_TEST_PRIOR_MIGRATIONS": prior_migrations,
        },
        check=True,
        timeout=30,
    )
    monkeypatch.setenv("TURSO_DATABASE_URL", db_url)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("EDGE_RELAY_TOKEN", "integration-edge-token")
    with open_db(db_url) as db:
        db.execute(
            """INSERT INTO printers (id, name, model_key, manufacturer, bed_x_mm, bed_y_mm, bed_z_mm)
               VALUES ('mock', 'Mock', 'prusa-core-one+', 'Mock', 250, 220, 270)"""
        )
        db.execute(
            """INSERT INTO print_submissions (id, title, email, request_hash)
               VALUES ('sub', 'Pending job', 'student@test.invalid', 'test')"""
        )
        db.execute(
            """INSERT INTO print_submission_parts
               (id, submission_id, position, filename, file_size_bytes, file_sha256, model,
                profile, material, color, supports, units, scale_percent, copies, mirror, rotation)
               VALUES ('part', 'sub', 0, 'part.stl', 1, 'test', X'00',
                       'standard', 'PLA', 'black', 'operator', 'mm', 100, 1, 0, '[]')"""
        )
        db.execute(
            """INSERT INTO dispatch_batches
               (id, printer_id, printer_model_key, title, material, color, profile, state, merged_gcode, submitted_at)
               VALUES ('batch', 'mock', 'prusa-core-one+', 'Pending plate', 'PLA', 'black',
                       'standard', 'dispatch_pending', X'4732380A', CURRENT_TIMESTAMP)"""
        )
        db.execute(
            """INSERT INTO part_slices
               (id, part_id, printer_model_key, status, gcode, duration_s)
               VALUES ('slice', 'part', 'prusa-core-one+', 'completed', X'4732380A', 60)"""
        )
        db.execute(
            """INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index, part_slice_id)
               VALUES ('batch', 'part', 0, 'slice')"""
        )
        db.execute(
            """INSERT INTO printer_commands
               (id, printer_id, batch_id, command_type, status, idempotency_key, payload)
               VALUES ('command', 'mock', 'batch', 'dispatch', 'pending', 'test-command', '{}')"""
        )

    sent = []

    class MockAdapter:
        def send_command(self, command, payload):
            sent.append((command, payload["gcode"]))

        def close(self):
            pass

    monkeypatch.setattr(printer_gateway, "get_adapter_for_printer", lambda *args, **kwargs: MockAdapter())
    with TestClient(create_app()) as client:
        edge_headers = {"Authorization": "Bearer integration-edge-token"}
        route = "/api/edge/printers/mock/commands"
        assert client.get(route, headers=edge_headers).json()["commands"] == []
        assert printer_gateway.dispatch_pending_commands("mock", db_url) == []
        assert sent == []

        with open_db(db_url) as db:
            db.execute("UPDATE print_submissions SET approval_status = 'approved' WHERE id = 'sub'")
        commands = client.get(route, headers=edge_headers).json()["commands"]
        assert [command["id"] for command in commands] == ["command"]
        assert printer_gateway.dispatch_pending_commands("mock", db_url)[0]["status"] == "acknowledged"
        assert sent == [("dispatch", b"G28\n")]
