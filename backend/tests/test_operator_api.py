"""Authenticated operator API integration tests against isolated PostgreSQL."""

import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from backend.operator_api import hash_password, verify_password
from backend.submissions import create_app


def test_password_hash_is_salted_and_verifiable():
    first = hash_password("correct horse battery staple")
    second = hash_password("correct horse battery staple")
    assert first != second
    assert verify_password("correct horse battery staple", first)
    assert not verify_password("wrong", first)


@pytest.fixture
def operator_database(monkeypatch):
    url = os.environ.get("PRINTHIVE_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set PRINTHIVE_TEST_DATABASE_URL to run PostgreSQL integration tests.")
    schema = f"operator_test_{uuid4().hex}"
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            dsn = make_conninfo(url, options=f"-c search_path={schema}")
            monkeypatch.setenv("DATABASE_URL", dsn)
            monkeypatch.setenv("FRONTEND_ORIGINS", "http://testserver")
            monkeypatch.setenv("EDGE_RELAY_TOKEN", "test-edge-token")
            with psycopg.connect(dsn) as db:
                root = Path(__file__).parents[1] / "sql"
                for name in ("print_submissions.sql", "slice_jobs.sql", "operator_flow.sql"):
                    db.execute((root / name).read_text())
                db.execute(
                    "INSERT INTO operators(username, display_name, password_hash) VALUES (%s, %s, %s)",
                    ("artus.m", "Artus M.", hash_password("long-test-password")),
                )
            yield dsn
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_login_session_dashboard_and_csrf(operator_database):
    with TestClient(create_app(), base_url="http://testserver") as client:
        bad = client.post(
            "/api/auth/operator/login",
            json={"username": "artus.m", "password": "wrong"},
        )
        assert bad.status_code == 401

        login = client.post(
            "/api/auth/operator/login",
            json={"username": "artus.m", "password": "long-test-password"},
        )
        assert login.status_code == 200
        assert login.json()["operator"]["display_name"] == "Artus M."
        assert client.get("/api/auth/session").status_code == 200
        dashboard = client.get("/api/operator/dashboard")
        assert dashboard.status_code == 200
        assert len(dashboard.json()["printers"]) == 2

        missing_csrf = client.post(
            "/api/operator/printers/bambu-h2d-pro/maintenance",
            json={"reason": "test", "idempotency_key": "maintenance-test-key"},
            headers={"Origin": "http://testserver"},
        )
        assert missing_csrf.status_code == 403
        csrf = client.cookies["printhive_csrf"]
        changed = client.post(
            "/api/operator/printers/bambu-h2d-pro/maintenance",
            json={"reason": "test", "idempotency_key": "maintenance-test-key"},
            headers={"Origin": "http://testserver", "X-CSRF-Token": csrf},
        )
        assert changed.status_code == 200
        assert changed.json()["state"] == "maintenance"

        telemetry = {
            "event_id": "telemetry-event-0001",
            "state": "available",
            "current_plate_id": None,
            "telemetry": {"bed_c": 34, "nozzle_c": 38},
        }
        assert client.post(
            "/api/edge/printers/bambu-h2d-pro/telemetry", json=telemetry
        ).status_code == 401
        edge = client.post(
            "/api/edge/printers/bambu-h2d-pro/telemetry",
            json=telemetry,
            headers={"Authorization": "Bearer test-edge-token"},
        )
        assert edge.status_code == 200
        assert edge.json()["state"] == "available"
        replay = client.post(
            "/api/edge/printers/bambu-h2d-pro/telemetry",
            json=telemetry,
            headers={"Authorization": "Bearer test-edge-token"},
        )
        assert replay.json()["idempotent_replay"] is True


def test_guided_clearance_is_atomic_idempotent_and_audited(operator_database):
    plate_id = uuid4()
    next_plate_id = uuid4()
    success_submission = uuid4()
    failed_submission = uuid4()
    success_part = uuid4()
    failed_part = uuid4()
    with psycopg.connect(operator_database) as db:
        operator_id = db.execute(
            "SELECT id FROM operators WHERE username = 'artus.m'"
        ).fetchone()[0]
        db.execute(
            "INSERT INTO staff_shifts(operator_id, starts_at, ends_at) VALUES (%s, now() - interval '1 hour', now() + interval '4 hours')",
            (operator_id,),
        )
        for submission_id, part_id, title, email in (
            (success_submission, success_part, "Phone stand", "pete@purdue.edu"),
            (failed_submission, failed_part, "Cable clip", "lee@purdue.edu"),
        ):
            db.execute(
                "INSERT INTO print_submissions(id, title, email, notes, request_hash) VALUES (%s, %s, %s, '', %s)",
                (submission_id, title, email, b"hash" + part_id.bytes[:4]),
            )
            db.execute(
                """INSERT INTO print_submission_parts
                       (id, submission_id, position, filename, settings, model,
                        model_sha256, lifecycle_status)
                   VALUES (%s, %s, 0, %s, '{}'::jsonb, %s, %s, 'printing')""",
                (part_id, submission_id, f"{title}.stl", b"model", part_id.bytes),
            )
        db.execute(
            """INSERT INTO print_plates
                   (id, printer_id, title, material, color, profile, status,
                    duration_s, finished_at)
               VALUES (%s, 'bambu-h2d-pro', 'Shared plate', 'PLA', 'black',
                       'standard', 'awaiting_clearance', 600, now())""",
            (plate_id,),
        )
        db.execute(
            """INSERT INTO print_plates
                   (id, printer_id, title, material, color, profile, status, duration_s)
               VALUES (%s, 'bambu-h2d-pro', 'Next plate', 'PLA', 'black',
                       'standard', 'planned', 900)""",
            (next_plate_id,),
        )
        db.execute(
            "INSERT INTO print_plate_parts(plate_id, part_id) VALUES (%s, %s), (%s, %s)",
            (plate_id, success_part, plate_id, failed_part),
        )
        db.execute(
            """UPDATE printers SET state = 'finished_needs_clearing',
                      current_plate_id = %s WHERE id = 'bambu-h2d-pro'""",
            (plate_id,),
        )

    with TestClient(create_app(), base_url="http://testserver") as client:
        login = client.post(
            "/api/auth/operator/login",
            json={"username": "artus.m", "password": "long-test-password"},
        )
        assert login.status_code == 200
        headers = {
            "Origin": "http://testserver",
            "X-CSRF-Token": client.cookies["printhive_csrf"],
        }
        invalid = client.patch(
            f"/api/operator/clearance-tasks/{plate_id}/parts/{success_part}",
            json={
                "expected_version": 1,
                "outcome": "success",
                "cubby_code": "NOT-A-CUBBY",
            },
            headers=headers,
        )
        assert invalid.status_code == 422

        succeeded = client.patch(
            f"/api/operator/clearance-tasks/{plate_id}/parts/{success_part}",
            json={
                "expected_version": 1,
                "outcome": "success",
                "cubby_code": "B-04",
            },
            headers=headers,
        )
        assert succeeded.status_code == 200
        assert succeeded.json()["version"] == 2
        failed = client.patch(
            f"/api/operator/clearance-tasks/{plate_id}/parts/{failed_part}",
            json={
                "expected_version": 2,
                "outcome": "bed_adhesion",
                "failure_note": "warped",
            },
            headers=headers,
        )
        assert failed.status_code == 200
        assert failed.json()["version"] == 3

        completion = {
            "expected_version": 3,
            "checklist": {
                "parts_removed": True,
                "plate_seated": True,
                "door_closed": True,
            },
            "printer_action": "start_next",
            "idempotency_key": "clearance-integration-key",
        }
        completed = client.post(
            f"/api/operator/clearance-tasks/{plate_id}/complete",
            json=completion,
            headers=headers,
        )
        assert completed.status_code == 200
        assert completed.json()["printer_status"] == "dispatch_pending"
        assert completed.json()["next_plate"]["id"] == str(next_plate_id)
        replay = client.post(
            f"/api/operator/clearance-tasks/{plate_id}/complete",
            json=completion,
            headers=headers,
        )
        assert replay.status_code == 200
        assert replay.json()["idempotent_replay"] is True

        picked_up = client.post(
            f"/api/operator/parts/{success_part}/picked-up", headers=headers
        )
        assert picked_up.status_code == 200
        assert picked_up.json()["lifecycle_status"] == "picked_up"

    with psycopg.connect(operator_database) as db:
        assert db.execute(
            "SELECT status FROM print_plates WHERE id = %s", (plate_id,)
        ).fetchone()[0] == "completed"
        assert db.execute(
            "SELECT status FROM print_plates WHERE id = %s", (next_plate_id,)
        ).fetchone()[0] == "dispatch_pending"
        assert db.execute(
            "SELECT lifecycle_status FROM print_submission_parts WHERE id = %s",
            (failed_part,),
        ).fetchone()[0] == "requeued"
        assert db.execute(
            "SELECT count(*) FROM notification_outbox WHERE part_id IN (%s, %s)",
            (success_part, failed_part),
        ).fetchone()[0] == 2
        assert db.execute(
            "SELECT count(*) FROM printer_commands WHERE plate_id = %s",
            (next_plate_id,),
        ).fetchone()[0] == 1
        assert db.execute(
            "SELECT bool_and(removed_at IS NOT NULL) FROM print_plate_parts WHERE plate_id = %s",
            (plate_id,),
        ).fetchone()[0] is True
