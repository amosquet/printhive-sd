"""Authenticated operator API integration tests against local Turso / libSQL."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.db import apply_drizzle_migrations, open_db
from backend.operator_api import (
    _digest_hex,
    _utc_iso,
    hash_password,
    seed_operator_defaults,
    verify_password,
)
from backend.submissions import create_app


def test_password_hash_is_salted_and_verifiable():
    first = hash_password("correct horse battery staple")
    second = hash_password("correct horse battery staple")
    assert first != second
    assert verify_password("correct horse battery staple", first)
    assert not verify_password("wrong", first)


@pytest.fixture
def operator_database(tmp_path, monkeypatch, seed_test_printers):
    db_path = tmp_path / "operator_test.db"
    url = f"file:{db_path}"
    apply_drizzle_migrations(url)
    monkeypatch.setenv("TURSO_DATABASE_URL", url)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("FRONTEND_ORIGINS", "http://testserver")
    monkeypatch.setenv("EDGE_RELAY_TOKEN", "test-edge-token")

    member_id = str(uuid4())
    non_org_member_id = str(uuid4())
    now_iso = _utc_iso()
    with open_db(url) as db:
        seed_operator_defaults(db)
        seed_test_printers(db)
        db.execute(
            "INSERT INTO members (id, created_at, updated_at) VALUES (?, ?, ?)",
            (member_id, now_iso, now_iso),
        )
        db.execute(
            """INSERT INTO member_identities
                   (provider, subject, member_id, display_name,
                    password_hash, role, organizer, active)
               VALUES ('hive', 'artus.m', ?, 'Artus M.', ?, 'operator', 1, 1)""",
            (member_id, hash_password("long-test-password")),
        )
        db.execute(
            "INSERT INTO members (id, created_at, updated_at) VALUES (?, ?, ?)",
            (non_org_member_id, now_iso, now_iso),
        )
        db.execute(
            """INSERT INTO member_identities
                   (provider, subject, member_id, display_name,
                    password_hash, role, organizer, active)
               VALUES ('hive', 'student.user', ?, 'Student', ?, NULL, 0, 1)""",
            (non_org_member_id, hash_password("student-password")),
        )
    return url


def _insert_submission_with_parts(
    db,
    *,
    title: str,
    email: str,
    filenames: list[str],
) -> tuple[str, list[str]]:
    sub_id = str(uuid4())
    now_iso = _utc_iso()
    db.execute(
        """INSERT INTO print_submissions
               (id, title, email, notes, request_hash, status, priority, created_at, updated_at)
           VALUES (?, ?, ?, '', ?, 'submitted', 0, ?, ?)""",
        (sub_id, title, email, sha256(sub_id.encode()).hexdigest(), now_iso, now_iso),
    )
    part_ids: list[str] = []
    for pos, name in enumerate(filenames):
        part_id = str(uuid4())
        part_ids.append(part_id)
        db.execute(
            """INSERT INTO print_submission_parts
                   (id, submission_id, position, filename, file_size_bytes,
                    file_sha256, model, profile, material, color, supports,
                    units, scale_percent, copies, mirror, rotation, created_at)
               VALUES (?, ?, ?, ?, 3, ?, ?, 'standard', 'PLA', 'Black', 'operator',
                       'mm', 100, 1, 0, '[1,0,0,0,1,0,0,0,1]', ?)""",
            (
                part_id,
                sub_id,
                pos,
                name,
                sha256(b"stl").hexdigest(),
                b"stl",
                now_iso,
            ),
        )
    return sub_id, part_ids


def test_login_session_logout_csrf_and_edge_relay(operator_database):
    with TestClient(create_app(), base_url="http://testserver") as client:
        bad = client.post(
            "/api/auth/operator/login",
            json={"username": "artus.m", "password": "wrong"},
        )
        assert bad.status_code == 401

        non_org_login = client.post(
            "/api/auth/operator/login",
            json={"username": "student.user", "password": "student-password"},
        )
        assert non_org_login.status_code == 401

        # Non-organizer session cookie must still be rejected even if present in DB.
        non_org_token = "non-organizer-session-token"
        with open_db(operator_database) as db:
            db.execute(
                """INSERT INTO member_sessions
                       (token_hash, provider, subject, organizer, csrf_hash, expires_at, created_at)
                   VALUES (?, 'hive', 'student.user', 0, ?, ?, ?)""",
                (
                    _digest_hex(non_org_token),
                    _digest_hex("non-org-csrf"),
                    _utc_iso(datetime.now(UTC) + timedelta(hours=1)),
                    _utc_iso(),
                ),
            )
        client.cookies.set("printhive_operator", non_org_token)
        assert client.get("/api/auth/session").status_code == 401
        client.cookies.clear()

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
        assert "current_plate_id" in dashboard.json()["printers"][0]

        missing_csrf = client.post(
            "/api/operator/printers/bambu-h2d-pro/maintenance",
            json={"reason": "test", "idempotency_key": "maintenance-test-key"},
            headers={"Origin": "http://testserver"},
        )
        assert missing_csrf.status_code == 403

        csrf = client.cookies["printhive_csrf"]
        bad_origin = client.post(
            "/api/operator/printers/bambu-h2d-pro/maintenance",
            json={"reason": "test", "idempotency_key": "maintenance-test-key"},
            headers={"Origin": "https://evil.example", "X-CSRF-Token": csrf},
        )
        assert bad_origin.status_code == 403

        changed = client.post(
            "/api/operator/printers/bambu-h2d-pro/maintenance",
            json={"reason": "test", "idempotency_key": "maintenance-test-key"},
            headers={"Origin": "http://testserver", "X-CSRF-Token": csrf},
        )
        assert changed.status_code == 200
        assert changed.json()["state"] == "maintenance"

        # Edge relay commands and ack
        assert (
            client.get("/api/edge/printers/bambu-h2d-pro/commands").status_code == 401
        )
        cmds = client.get(
            "/api/edge/printers/bambu-h2d-pro/commands",
            headers={"Authorization": "Bearer test-edge-token"},
        )
        assert cmds.status_code == 200
        assert len(cmds.json()["commands"]) == 1
        cmd_id = cmds.json()["commands"][0]["id"]
        ack = client.post(
            f"/api/edge/commands/{cmd_id}/ack",
            json={"status": "acknowledged"},
            headers={"Authorization": "Bearer test-edge-token"},
        )
        assert ack.status_code == 200
        assert ack.json()["status"] == "acknowledged"

        telemetry = {
            "event_id": "telemetry-event-0001",
            "state": "printing",
            "current_plate_id": None,
            "telemetry": {"bed_c": 60, "nozzle_c": 215, "progress_pct": 64},
        }
        assert (
            client.post(
                "/api/edge/printers/bambu-h2d-pro/telemetry", json=telemetry
            ).status_code
            == 401
        )
        edge = client.post(
            "/api/edge/printers/bambu-h2d-pro/telemetry",
            json=telemetry,
            headers={"Authorization": "Bearer test-edge-token"},
        )
        assert edge.status_code == 200
        assert edge.json()["state"] == "maintenance"
        printers_after = client.get("/api/operator/printers").json()["printers"]
        bambu = next(p for p in printers_after if p["id"] == "bambu-h2d-pro")
        assert bambu["progress_pct"] == 64.0
        replay = client.post(
            "/api/edge/printers/bambu-h2d-pro/telemetry",
            json=telemetry,
            headers={"Authorization": "Bearer test-edge-token"},
        )
        assert replay.status_code == 200
        assert replay.json()["idempotent_replay"] is True

        # Logout revokes session
        logged_out = client.delete(
            "/api/auth/session",
            headers={"Origin": "http://testserver", "X-CSRF-Token": csrf},
        )
        assert logged_out.status_code == 204
        assert client.get("/api/auth/session").status_code == 401


def test_clearance_flow_updates_parts_cubbies_and_dispatches_next(operator_database):
    plate_id = str(uuid4())
    next_plate_id = str(uuid4())
    now = datetime.now(UTC)
    now_iso = _utc_iso(now)

    with open_db(operator_database) as db:
        _, (success_part, failed_part) = _insert_submission_with_parts(
            db,
            title="Clearance test",
            email="student@purdue.edu",
            filenames=["a.stl", "b.stl"],
        )
        next_submission, (next_part,) = _insert_submission_with_parts(
            db, title="Next bracket", email="student@purdue.edu", filenames=["next.stl"],
        )
        db.execute("UPDATE print_submissions SET approval_status = 'approved' WHERE id = ?", (next_submission,))
        db.execute(
            """INSERT INTO staff_shifts (id, staff_name, starts_at, ends_at)
               VALUES (?, 'Artus M.', ?, ?)""",
            (
                str(uuid4()),
                _utc_iso(now - timedelta(hours=1)),
                _utc_iso(now + timedelta(hours=2)),
            ),
        )
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, duration_s, submitted_at, finished_at)
               VALUES (?, 'bambu-h2d-pro', 'bambu-h2d-pro', 'Phone stand + Clip',
                       'PLA', 'Black', 'standard', 'printing', 900, ?, ?)""",
            (plate_id, _utc_iso(now - timedelta(minutes=30)), None),
        )
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, duration_s, submitted_at)
               VALUES (?, 'bambu-h2d-pro', 'bambu-h2d-pro', 'Next bracket',
                       'PLA', 'Black', 'standard', 'ready', 600, ?)""",
            (next_plate_id, now_iso),
        )
        db.execute(
            """INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index)
               VALUES (?, ?, 0), (?, ?, 0), (?, ?, 0)""",
            (plate_id, success_part, plate_id, failed_part, next_plate_id, next_part),
        )
        db.execute(
            """UPDATE printers
               SET status = 'printing', active_batch_id = ?
               WHERE id = 'bambu-h2d-pro'""",
            (plate_id,),
        )

    with TestClient(create_app(), base_url="http://testserver") as client:
        # Transition batch to awaiting_clearance via edge telemetry
        finished_tel = client.post(
            "/api/edge/printers/bambu-h2d-pro/telemetry",
            json={
                "event_id": "telemetry-finish-0001",
                "state": "finished_needs_clearing",
                "current_plate_id": plate_id,
                "telemetry": {"bed_c": 32, "nozzle_c": 45},
            },
            headers={"Authorization": "Bearer test-edge-token"},
        )
        assert finished_tel.status_code == 200

        login = client.post(
            "/api/auth/operator/login",
            json={"username": "artus.m", "password": "long-test-password"},
        )
        assert login.status_code == 200
        headers = {
            "Origin": "http://testserver",
            "X-CSRF-Token": client.cookies["printhive_csrf"],
        }

        printers_res = client.get("/api/operator/printers")
        assert printers_res.status_code == 200
        bambu = next(
            p for p in printers_res.json()["printers"] if p["id"] == "bambu-h2d-pro"
        )
        assert bambu["current_plate_id"] == plate_id
        assert bambu["state"] == "finished_needs_clearing"

        task_res = client.get(f"/api/operator/clearance-tasks/{plate_id}")
        assert task_res.status_code == 200
        assert task_res.json()["next_plate"]["id"] == next_plate_id

        invalid = client.patch(
            f"/api/operator/clearance-tasks/{plate_id}/parts/{success_part}",
            json={
                "expected_version": 2,
                "outcome": "success",
                "cubby_code": "NOT-A-CUBBY",
            },
            headers=headers,
        )
        assert invalid.status_code == 422

        stale = client.patch(
            f"/api/operator/clearance-tasks/{plate_id}/parts/{success_part}",
            json={
                "expected_version": 1,
                "outcome": "success",
                "cubby_code": "B-04",
            },
            headers=headers,
        )
        assert stale.status_code == 409

        succeeded = client.patch(
            f"/api/operator/clearance-tasks/{plate_id}/parts/{success_part}",
            json={
                "expected_version": 2,
                "outcome": "success",
                "cubby_code": "B-04",
            },
            headers=headers,
        )
        assert succeeded.status_code == 200
        assert succeeded.json()["version"] == 3

        failed = client.patch(
            f"/api/operator/clearance-tasks/{plate_id}/parts/{failed_part}",
            json={
                "expected_version": 3,
                "outcome": "bed_adhesion",
                "failure_note": "warped",
            },
            headers=headers,
        )
        assert failed.status_code == 200
        assert failed.json()["version"] == 4

        completion = {
            "expected_version": 4,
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
        assert completed.json()["next_plate"]["id"] == next_plate_id

        replay = client.post(
            f"/api/operator/clearance-tasks/{plate_id}/complete",
            json=completion,
            headers=headers,
        )
        assert replay.status_code == 200
        assert replay.json()["idempotent_replay"] is True

        history = client.get("/api/operator/completed-prints?range=today")
        assert history.status_code == 200
        assert len(history.json()["prints"]) == 2
        assert history.json()["prints"][0]["cleared_by"] == "Artus M."

        picked_up = client.post(
            f"/api/operator/parts/{success_part}/picked-up", headers=headers
        )
        assert picked_up.status_code == 200
        assert picked_up.json()["lifecycle_status"] == "picked_up"

    with open_db(operator_database) as db:
        assert (
            db.execute(
                "SELECT state FROM dispatch_batches WHERE id = ?", (plate_id,)
            ).fetchone()[0]
            == "completed"
        )
        assert (
            db.execute(
                "SELECT state FROM dispatch_batches WHERE id = ?", (next_plate_id,)
            ).fetchone()[0]
            == "dispatch_pending"
        )
        assert (
            db.execute(
                "SELECT status, active_batch_id FROM printers WHERE id = 'bambu-h2d-pro'"
            ).fetchone()
            == ("dispatch_pending", next_plate_id)
        )
        assert (
            db.execute(
                "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?",
                (failed_part,),
            ).fetchone()[0]
            == "requeued"
        )
        assert (
            db.execute(
                "SELECT status, cubby FROM print_submissions WHERE id = (SELECT submission_id FROM print_submission_parts WHERE id = ?)",
                (success_part,),
            ).fetchone()
            == ("queued", "B-04")
        )
        assert (
            db.execute(
                "SELECT count(*) FROM notification_outbox WHERE part_id IN (?, ?)",
                (success_part, failed_part),
            ).fetchone()[0]
            == 2
        )
        assert (
            db.execute(
                "SELECT count(*) FROM printer_commands WHERE batch_id = ?",
                (next_plate_id,),
            ).fetchone()[0]
            == 1
        )
        removed = db.execute(
            "SELECT removed_at FROM dispatch_batch_items WHERE batch_id = ?",
            (plate_id,),
        ).fetchall()
        assert len(removed) == 2
        assert all(row[0] is not None for row in removed)
        audit_count = db.execute(
            "SELECT count(*) FROM audit_events"
        ).fetchone()[0]
        assert audit_count >= 4
        action = db.execute(
            "SELECT response FROM operator_actions WHERE idempotency_key = 'clearance-integration-key'"
        ).fetchone()
        assert json.loads(action[0])["task_status"] == "completed"


def _login_organizer(client: TestClient) -> None:
    response = client.post(
        "/api/auth/operator/login",
        json={"username": "artus.m", "password": "long-test-password"},
    )
    assert response.status_code == 200


def test_dashboard_printers_and_clearance_payload_fields(operator_database):
    """PR #41 review: cover the new dashboard/printers/clearance_task payload fields."""
    now = datetime.now(UTC)
    now_iso = _utc_iso(now)
    plate_id = str(uuid4())
    printing_id = str(uuid4())
    ready_id = str(uuid4())

    with open_db(operator_database) as db:
        _, (part_id,) = _insert_submission_with_parts(
            db, title="Phone stand", email="pete@purdue.edu", filenames=["phone_stand.stl"]
        )
        db.execute(
            """INSERT INTO dispatch_batches
               (id, printer_id, printer_model_key, material, color, profile, state,
                initial_priority, duration_s, submitted_at, started_at, finished_at,
                requeue_count, created_at, updated_at, title, version)
               VALUES (?, 'bambu-h2d-pro', 'bambu-h2d-pro', 'PLA', 'black', 'standard',
                       'awaiting_clearance', 0, 3600, ?, ?, ?, 0, ?, ?, 'Plate A', 1)""",
            (plate_id, now_iso, _utc_iso(now - timedelta(hours=1)), _utc_iso(now - timedelta(minutes=5)), now_iso, now_iso),
        )
        db.execute(
            "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index) VALUES (?, ?, 0)",
            (plate_id, part_id),
        )
        db.execute(
            """INSERT INTO dispatch_batches
               (id, printer_id, printer_model_key, material, color, profile, state,
                initial_priority, duration_s, submitted_at, started_at, finished_at,
                requeue_count, created_at, updated_at, title, version)
               VALUES (?, 'prusa-core-one+', 'prusa-core-one+', 'PLA', 'white', 'standard',
                       'printing', 0, 7500, ?, ?, NULL, 0, ?, ?, 'Bracket v2', 1)""",
            (printing_id, now_iso, _utc_iso(now - timedelta(hours=1)), now_iso, now_iso),
        )
        db.execute(
            """INSERT INTO dispatch_batches
               (id, printer_id, printer_model_key, material, color, profile, state,
                initial_priority, duration_s, submitted_at, started_at, finished_at,
                requeue_count, created_at, updated_at, title, version)
               VALUES (?, NULL, 'bambu-h2d-pro', 'PLA', 'black', 'standard',
                       'ready', 0, 3900, ?, NULL, NULL, 0, ?, ?, 'Drone arm ×3', 1)""",
            (ready_id, now_iso, now_iso, now_iso),
        )
        ready_submission, (ready_part,) = _insert_submission_with_parts(
            db, title="Ready plate", email="pete@purdue.edu", filenames=["ready.stl"]
        )
        db.execute("UPDATE print_submissions SET approval_status = 'approved' WHERE id = ?", (ready_submission,))
        db.execute(
            "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index) VALUES (?, ?, 0)",
            (ready_id, ready_part),
        )
        db.execute(
            """UPDATE printers SET active_batch_id = ?, status = 'finished_needs_clearing'
               WHERE id = 'bambu-h2d-pro'""",
            (plate_id,),
        )
        db.execute(
            """UPDATE printers SET active_batch_id = ?, status = 'printing', progress_pct = 96
               WHERE id = 'prusa-core-one+'""",
            (printing_id,),
        )
        db.execute(
            """INSERT INTO staff_shifts (id, staff_name, starts_at, ends_at)
               VALUES (?, 'Artus M.', ?, ?)""",
            (str(uuid4()), _utc_iso(now - timedelta(hours=1)), _utc_iso(now + timedelta(hours=3))),
        )

    with TestClient(create_app(), base_url="http://testserver") as client:
        _login_organizer(client)

        dashboard = client.get("/api/operator/dashboard")
        assert dashboard.status_code == 200
        payload = dashboard.json()
        assert payload["shift"]["starts_at"]
        task = next(t for t in payload["tasks"] if t["id"] == plate_id)
        assert task["part_count"] == 1
        assert task["parts"][0]["email"] == "pete@purdue.edu"
        assert task["parts"][0]["title"] == "Phone stand"
        upcoming = {u["id"]: u for u in payload["upcoming"]}
        assert upcoming[printing_id]["printer_name"] == "Prusa Core ONE+"
        assert upcoming[printing_id]["material"] == "PLA"
        assert upcoming[ready_id]["printer_name"] is None

        printers = client.get("/api/operator/printers").json()["printers"]
        bambu = next(p for p in printers if p["id"] == "bambu-h2d-pro")
        assert bambu["current_job_title"] == "Plate A"
        prusa = next(p for p in printers if p["id"] == "prusa-core-one+")
        assert prusa["current_job_title"] == "Bracket v2"
        assert prusa["last_job_title"] is None  # no completed batch yet

        task_detail = client.get(f"/api/operator/clearance-tasks/{plate_id}")
        assert task_detail.status_code == 200
        assert task_detail.json()["shift"]["starts_at"]
        assert task_detail.json()["next_plate"]["id"] == ready_id


def test_dashboard_empty_tasks_and_no_shift(operator_database):
    """Empty inbox and no active staff shift should return empty tasks / null shift."""
    with TestClient(create_app(), base_url="http://testserver") as client:
        _login_organizer(client)
        payload = client.get("/api/operator/dashboard").json()
        assert payload["tasks"] == []
        assert payload["upcoming"] == []
        assert payload["shift"] is None
        printers = client.get("/api/operator/printers").json()["printers"]
        assert all(p["current_job_title"] is None and p["last_job_title"] is None for p in printers)


def test_partial_clearance_per_copy_index(operator_database):
    plate_id = str(uuid4())
    now_iso = _utc_iso(datetime.now(UTC))

    with open_db(operator_database) as db:
        sub_id, (part_id,) = _insert_submission_with_parts(
            db,
            title="Two copies",
            email="student@purdue.edu",
            filenames=["widget.stl"],
        )
        db.execute("UPDATE print_submissions SET approval_status = 'approved' WHERE id = ?", (sub_id,))
        db.execute("UPDATE print_submission_parts SET copies = 2 WHERE id = ?", (part_id,))
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, version, duration_s, submitted_at)
               VALUES (?, 'bambu-h2d-pro', 'bambu-h2d-pro', 'Two copies',
                       'PLA', 'Black', 'standard', 'awaiting_clearance', 1, 600, ?)""",
            (plate_id, now_iso),
        )
        db.execute(
            """INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index)
               VALUES (?, ?, 0), (?, ?, 1)""",
            (plate_id, part_id, plate_id, part_id),
        )
        db.commit()

    with TestClient(create_app(), base_url="http://testserver") as client:
        _login_organizer(client)
        headers = {"Origin": "http://testserver", "X-CSRF-Token": client.cookies["printhive_csrf"]}

        r0 = client.patch(
            f"/api/operator/clearance-tasks/{plate_id}/parts/{part_id}",
            json={
                "expected_version": 1,
                "outcome": "success",
                "cubby_code": "A-01",
                "copy_index": 0,
            },
            headers=headers,
        )
        assert r0.status_code == 200, r0.text
        ver = r0.json()["version"]

        r1 = client.patch(
            f"/api/operator/clearance-tasks/{plate_id}/parts/{part_id}",
            json={
                "expected_version": ver,
                "outcome": "bed_adhesion",
                "copy_index": 1,
            },
            headers=headers,
        )
        assert r1.status_code == 200, r1.text
        ver = r1.json()["version"]

        comp = client.post(
            f"/api/operator/clearance-tasks/{plate_id}/complete",
            json={
                "expected_version": ver,
                "idempotency_key": f"idem-{plate_id}",
                "checklist": {
                    "parts_removed": True,
                    "plate_seated": True,
                    "door_closed": True,
                },
                "printer_action": "hold",
            },
            headers=headers,
        )
        assert comp.status_code == 200, comp.text

    with open_db(operator_database) as db:
        part_row = db.execute(
            "SELECT lifecycle_status, current_cubby_code FROM print_submission_parts WHERE id = ?",
            (part_id,),
        ).fetchone()
        assert part_row is not None
        assert part_row[0] == "requeued"
        assert part_row[1] == "A-01"
        sub_row = db.execute(
            "SELECT status FROM print_submissions WHERE id = ?", (sub_id,)
        ).fetchone()
        assert sub_row is not None
        assert sub_row[0] != "ready"
        notif_count = db.execute(
            "SELECT count(*) FROM notification_outbox WHERE part_id = ?", (part_id,)
        ).fetchone()[0]
        assert notif_count == 1


def test_update_printer_preserves_redacted_camera_credentials(operator_database):
    secret_url = "rtsp://admin:supersecret@192.168.1.50:554/stream"
    redacted_url = "rtsp://admin:***@192.168.1.50:554/stream"

    with TestClient(create_app(), base_url="http://testserver") as client:
        _login_organizer(client)
        headers = {"Origin": "http://testserver", "X-CSRF-Token": client.cookies["printhive_csrf"]}

        cam_res = client.patch(
            "/api/operator/printers/bambu-h2d-pro/camera",
            json={"camera_stream_url": secret_url},
            headers=headers,
        )
        assert cam_res.status_code == 200
        assert cam_res.json()["camera_stream_url"] == redacted_url

        upd = client.patch(
            "/api/operator/printers/bambu-h2d-pro",
            json={"display_name": "Bambu Renamed", "camera_stream_url": redacted_url},
            headers=headers,
        )
        assert upd.status_code == 200
        assert upd.json()["printer"]["camera_stream_url"] == redacted_url

    with open_db(operator_database) as db:
        raw = db.execute(
            "SELECT camera_stream_url FROM printers WHERE id = 'bambu-h2d-pro'"
        ).fetchone()[0]
        assert raw == secret_url


def test_edge_telemetry_does_not_clear_active_batch_or_bed_clear(operator_database):
    plate_id = str(uuid4())
    old_start = _utc_iso(datetime.now(UTC) - timedelta(minutes=10))
    with open_db(operator_database) as db:
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, duration_s, submitted_at, started_at)
               VALUES (?, 'bambu-h2d-pro', 'bambu-h2d-pro', 'Active Print',
                       'PLA', 'Black', 'standard', 'printing', 900, ?, ?)""",
            (plate_id, old_start, old_start),
        )
        db.execute(
            """UPDATE printers
               SET status = 'printing', bed_clear = 0, active_batch_id = ?
               WHERE id = 'bambu-h2d-pro'""",
            (plate_id,),
        )
        db.commit()

    with TestClient(create_app(), base_url="http://testserver") as client:
        res = client.post(
            "/api/edge/printers/bambu-h2d-pro/telemetry",
            json={
                "event_id": "telemetry-active-guard-1",
                "state": "available",
                "current_plate_id": None,
                "telemetry": {"bed_c": 30, "nozzle_c": 40},
            },
            headers={"Authorization": "Bearer test-edge-token"},
        )
        assert res.status_code == 200
        assert res.json()["state"] == "finished_needs_clearing"

    with open_db(operator_database) as db:
        p_row = db.execute(
            "SELECT status, bed_clear, active_batch_id FROM printers WHERE id = 'bambu-h2d-pro'"
        ).fetchone()
        assert p_row == ("finished_needs_clearing", 0, plate_id)
        b_state = db.execute(
            "SELECT state FROM dispatch_batches WHERE id = ?", (plate_id,)
        ).fetchone()[0]
        assert b_state == "awaiting_clearance"


def test_complete_clearance_respects_shifts_and_does_not_fallback_dispatch(
    operator_database, monkeypatch
):
    from backend import dispatch_worker

    called = False

    def fail_dispatch(*_args, **_kwargs):
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(dispatch_worker, "schedule_and_dispatch_printers", fail_dispatch)

    plate_id = str(uuid4())
    too_long_id = str(uuid4())
    now = datetime.now(UTC)
    now_iso = _utc_iso(now)

    with open_db(operator_database) as db:
        _, (part_id,) = _insert_submission_with_parts(
            db, title="Done", email="s@purdue.edu", filenames=["done.stl"]
        )
        sub_long, (long_part_id,) = _insert_submission_with_parts(
            db, title="Too Long", email="s@purdue.edu", filenames=["long.stl"]
        )
        db.execute("UPDATE print_submissions SET approval_status = 'approved' WHERE id = ?", (sub_long,))
        db.execute(
            """INSERT INTO staff_shifts (id, staff_name, starts_at, ends_at)
               VALUES (?, 'Staff', ?, ?)""",
            (str(uuid4()), _utc_iso(now - timedelta(minutes=10)), _utc_iso(now + timedelta(minutes=5))),
        )
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, version, duration_s, submitted_at)
               VALUES (?, 'bambu-h2d-pro', 'bambu-h2d-pro', 'Done', 'PLA', 'Black',
                       'standard', 'awaiting_clearance', 1, 600, ?)""",
            (plate_id, now_iso),
        )
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, version, duration_s, submitted_at)
               VALUES (?, 'bambu-h2d-pro', 'bambu-h2d-pro', 'Too Long', 'PLA', 'Black',
                       'standard', 'ready', 1, 3600, ?)""",
            (too_long_id, now_iso),
        )
        db.execute(
            "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index) VALUES (?, ?, 0), (?, ?, 0)",
            (plate_id, part_id, too_long_id, long_part_id),
        )
        db.commit()

    with TestClient(create_app(), base_url="http://testserver") as client:
        _login_organizer(client)
        headers = {"Origin": "http://testserver", "X-CSRF-Token": client.cookies["printhive_csrf"]}
        p_res = client.patch(
            f"/api/operator/clearance-tasks/{plate_id}/parts/{part_id}",
            json={"expected_version": 1, "outcome": "success", "cubby_code": "A-01"},
            headers=headers,
        )
        assert p_res.status_code == 200
        comp = client.post(
            f"/api/operator/clearance-tasks/{plate_id}/complete",
            json={
                "expected_version": p_res.json()["version"],
                "checklist": {"parts_removed": True, "plate_seated": True, "door_closed": True},
                "printer_action": "start_next",
                "idempotency_key": f"shift-guard-{plate_id}",
            },
            headers=headers,
        )
        assert comp.status_code == 200, comp.text
        assert comp.json()["next_plate"] is None
        assert comp.json()["printer_status"] == "available"
        # remaining > 0 so fallback dispatch runs (dispatch_worker enforces FR-10 itself).
        assert called is True

        # With remaining <= 0 (shift already ended), fallback dispatch must NOT run.
        called = False
        plate_id_2 = str(uuid4())
        with open_db(operator_database) as db:
            db.execute("UPDATE staff_shifts SET starts_at = ?, ends_at = ?", (
                (now - timedelta(hours=2)).replace(tzinfo=None).isoformat(),
                (now - timedelta(minutes=1)).replace(tzinfo=None).isoformat(),
            ))
            db.execute(
                """INSERT INTO dispatch_batches
                       (id, printer_id, printer_model_key, title, material, color,
                        profile, state, version, duration_s, submitted_at)
                   VALUES (?, 'bambu-h2d-pro', 'bambu-h2d-pro', 'Done 2', 'PLA', 'Black',
                           'standard', 'awaiting_clearance', 1, 600, ?)""",
                (plate_id_2, now_iso),
            )
            db.execute(
                "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index) VALUES (?, ?, 0)",
                (plate_id_2, part_id),
            )
            db.commit()
        p_res_2 = client.patch(
            f"/api/operator/clearance-tasks/{plate_id_2}/parts/{part_id}",
            json={"expected_version": 1, "outcome": "success", "cubby_code": "A-01"},
            headers=headers,
        )
        assert p_res_2.status_code == 200
        comp_2 = client.post(
            f"/api/operator/clearance-tasks/{plate_id_2}/complete",
            json={
                "expected_version": p_res_2.json()["version"],
                "checklist": {"parts_removed": True, "plate_seated": True, "door_closed": True},
                "printer_action": "start_next",
                "idempotency_key": f"shift-guard-{plate_id_2}",
            },
            headers=headers,
        )
        assert comp_2.status_code == 200, comp_2.text
        assert comp_2.json()["next_plate"] is None
        assert called is False

        # Reusing the same idempotency key for a different printer/entity must return 409.
        bad_reuse = client.post(
            "/api/operator/printers/prusa-core-one+/maintenance",
            json={"reason": "test", "idempotency_key": "reuse-maint-key"},
            headers=headers,
        )
        assert bad_reuse.status_code == 200
        mismatch = client.post(
            "/api/operator/printers/bambu-h2d-pro/maintenance",
            json={"reason": "test", "idempotency_key": "reuse-maint-key"},
            headers=headers,
        )
        assert mismatch.status_code == 409


def test_update_telemetry_preserves_dispatch_pending_and_rate_limiter_prunes(
    operator_database, monkeypatch
):
    from backend.operator_api import (
        _RATE_LIMIT_BUCKETS,
        check_rate_limit,
        clear_rate_limits,
        parse_rate_limit,
    )

    plate_id = str(uuid4())
    now_iso = _utc_iso()
    with open_db(operator_database) as db:
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, duration_s, submitted_at)
               VALUES (?, 'bambu-h2d-pro', 'bambu-h2d-pro', 'Pending Upload',
                       'PLA', 'Black', 'standard', 'dispatch_pending', 900, ?)""",
            (plate_id, now_iso),
        )
        db.execute(
            """UPDATE printers
               SET status = 'dispatch_pending', active_batch_id = ?
               WHERE id = 'bambu-h2d-pro'""",
            (plate_id,),
        )
        db.commit()

    with TestClient(create_app(), base_url="http://testserver") as client:
        res = client.post(
            "/api/edge/printers/bambu-h2d-pro/telemetry",
            json={
                "event_id": "telemetry-pending-guard-1",
                "state": "available",
                "current_plate_id": None,
                "telemetry": {"bed_c": 25},
            },
            headers={"Authorization": "Bearer test-edge-token"},
        )
        assert res.status_code == 200
        assert res.json()["state"] == "dispatch_pending"

    with open_db(operator_database) as db:
        assert db.execute(
            "SELECT status, active_batch_id FROM printers WHERE id = 'bambu-h2d-pro'"
        ).fetchone() == ("dispatch_pending", plate_id)

    # Rate limit env var safe parsing & empty bucket pruning.
    monkeypatch.setenv("RATE_LIMIT_TEST", "")
    assert parse_rate_limit("RATE_LIMIT_TEST", 25) == 25
    monkeypatch.setenv("RATE_LIMIT_TEST", "not-a-number")
    assert parse_rate_limit("RATE_LIMIT_TEST", 25) == 25
    monkeypatch.setenv("RATE_LIMIT_TEST", "42")
    assert parse_rate_limit("RATE_LIMIT_TEST", 25) == 42

    clear_rate_limits()
    import time
    from collections import deque
    from types import SimpleNamespace

    fake_req = SimpleNamespace(client=SimpleNamespace(host="1.2.3.4"))
    _RATE_LIMIT_BUCKETS["stale:1.2.3.4"] = deque([time.monotonic() - 120.0])
    check_rate_limit(fake_req, "fresh", 5, window_seconds=60.0)
    assert "stale:1.2.3.4" not in _RATE_LIMIT_BUCKETS
    assert "fresh:1.2.3.4" in _RATE_LIMIT_BUCKETS
    clear_rate_limits()


def test_cancel_active_print_scrubs_error_detail(operator_database, monkeypatch):
    from backend import printer_gateway
    from backend.printers.base import PrinterUnavailableError

    def boom(*_args, **_kwargs):
        raise PrinterUnavailableError("secret-internal-lan-ip-10.0.0.9")

    monkeypatch.setattr(printer_gateway, "dispatch_command", boom)
    with open_db(operator_database) as db:
        db.execute(
            """INSERT INTO printer_connections (printer_id, provider, transport, config, credentials, enabled)
               VALUES ('bambu-h2d-pro', 'klipper', 'direct', '{"base_url":"http://10.0.0.9"}', '{}', 1)"""
        )
        db.execute("UPDATE printers SET status = 'printing' WHERE id = 'bambu-h2d-pro'")
        db.commit()

    with TestClient(create_app(), base_url="http://testserver") as client:
        _login_organizer(client)
        headers = {"Origin": "http://testserver", "X-CSRF-Token": client.cookies["printhive_csrf"]}
        res = client.post("/api/operator/printers/bambu-h2d-pro/cancel", headers=headers)
        assert res.status_code == 502
        assert "10.0.0.9" not in res.text
        assert "secret-internal" not in res.text


def test_confirm_bed_clear_lifecycle_and_guards(operator_database, monkeypatch):
    from backend import dispatch_worker, printer_gateway
    from backend.printers.base import UploadResult

    batch_id = str(uuid4())
    next_sub_id = str(uuid4())
    next_part_id = str(uuid4())
    now = _utc_iso()
    with open_db(operator_database) as db:
        db.execute(
            """INSERT INTO printer_connections (printer_id, provider, transport, config, credentials, enabled)
               VALUES ('bambu-h2d-pro', 'klipper', 'direct', '{"base_url":"http://127.0.0.1:7125"}', '{}', 1)"""
        )
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color, profile, state, submitted_at, started_at, updated_at)
               VALUES (?, 'bambu-h2d-pro', 'bambu-h2d-pro', 'Active Job', 'PLA', 'black', 'standard', 'printing', ?, ?, ?)""",
            (batch_id, now, now, now),
        )
        db.execute(
            """UPDATE printers
               SET status = 'printing', active_batch_id = ?, bed_clear = 1, updated_at = ?
               WHERE id = 'bambu-h2d-pro'""",
            (batch_id, now),
        )
        # Seed an approved, sliced next print.
        db.execute(
            """INSERT INTO print_submissions
                   (id, title, email, notes, request_hash, status, approval_status, priority, created_at, updated_at)
               VALUES (?, 'Next Print', 'student@purdue.edu', '', ?, 'submitted', 'approved', 0, ?, ?)""",
            (next_sub_id, sha256(next_sub_id.encode()).hexdigest(), now, now),
        )
        stl = b"solid x\nendsolid x\n"
        db.execute(
            """INSERT INTO print_submission_parts
                   (id, submission_id, position, filename, file_size_bytes, file_sha256, model,
                    profile, material, color, supports, units, scale_percent, copies, mirror,
                    rotation, lifecycle_status, created_at)
               VALUES (?, ?, 0, 'next.stl', ?, ?, ?, 'standard', 'PLA', 'black', 'operator',
                       'mm', 100, 1, 0, '[1,0,0,0,1,0,0,0,1]', 'submitted', ?)""",
            (next_part_id, next_sub_id, len(stl), sha256(stl).hexdigest(), stl, now),
        )
        db.execute(
            """INSERT INTO part_slices
                   (id, part_id, printer_model_key, status, gcode, gcode_sha256, duration_s, filament_mm, created_at, updated_at)
               VALUES (?, ?, 'bambu-h2d-pro', 'completed', ?, ?, 600.0, 1200.0, ?, ?)""",
            (str(uuid4()), next_part_id, b"; GCODE", sha256(b"; GCODE").hexdigest(), now, now),
        )

    uploads: list[str] = []

    class FakeAdapter:
        def send_command(self, *_args, **_kwargs):
            return None

        def upload_gcode(self, filename: str, _gcode: bytes, *, start_print: bool = False):
            uploads.append(filename)
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda *_args, **_kwargs: FakeAdapter(),
    )
    monkeypatch.setattr(printer_gateway, "dispatch_command", lambda *_args, **_kwargs: None)

    with TestClient(create_app(), base_url="http://testserver") as client:
        _login_organizer(client)
        operator_id = client.get("/api/auth/session").json()["operator"]["id"]
        headers = {"Origin": "http://testserver", "X-CSRF-Token": client.cookies["printhive_csrf"]}

        # Missing CSRF rejected.
        assert (
            client.post(
                "/api/operator/printers/bambu-h2d-pro/confirm-bed-clear",
                headers={"Origin": "http://testserver"},
            ).status_code
            == 403
        )
        # Unknown printer -> 404.
        assert (
            client.post(
                "/api/operator/printers/does-not-exist/confirm-bed-clear",
                headers=headers,
            ).status_code
            == 404
        )
        # Cannot confirm bed clear while printing -> 409.
        assert (
            client.post(
                "/api/operator/printers/bambu-h2d-pro/confirm-bed-clear",
                headers=headers,
            ).status_code
            == 409
        )

        # Cancel active print -> bed_cleared False, needs_bed_clearance True, auto-dispatch blocked.
        cancel_res = client.post("/api/operator/printers/bambu-h2d-pro/cancel", headers=headers)
        assert cancel_res.status_code == 200
        printers_list = client.get("/api/operator/printers").json()["printers"]
        h2d = next(p for p in printers_list if p["id"] == "bambu-h2d-pro")
        assert h2d["bed_cleared"] is False
        assert h2d["needs_bed_clearance"] is True
        assert dispatch_worker.dispatch_next_for_printer(operator_database, "bambu-h2d-pro") is None

        # Standalone confirm bed clear -> clears flag, writes audit event, unblocks dispatch.
        clear_res = client.post(
            "/api/operator/printers/bambu-h2d-pro/confirm-bed-clear",
            headers=headers,
            json={"dispatch_next": False},
        )
        assert clear_res.status_code == 200
        cleared = clear_res.json()
        assert cleared["bed_cleared"] is True
        assert cleared["needs_bed_clearance"] is False
        assert cleared["state"] == "available"

        with open_db(operator_database) as db:
            audit = db.execute(
                """SELECT member_id, event_type, entity_type, entity_id
                   FROM audit_events
                   WHERE event_type = 'bed_cleared_standalone' AND entity_id = 'bambu-h2d-pro'"""
            ).fetchone()
            assert audit == (operator_id, "bed_cleared_standalone", "printer", "bambu-h2d-pro")

        dispatched = dispatch_worker.dispatch_next_for_printer(operator_database, "bambu-h2d-pro")
        assert dispatched is not None
        assert dispatched["printer_id"] == "bambu-h2d-pro"
        assert len(uploads) == 1

        # Active plate still attached (awaiting_clearance) -> 409.
        with open_db(operator_database) as db:
            db.execute(
                "UPDATE printers SET status = 'finished_needs_clearing' WHERE id = 'bambu-h2d-pro'"
            )
        assert (
            client.post(
                "/api/operator/printers/bambu-h2d-pro/confirm-bed-clear",
                headers=headers,
            ).status_code
            == 409
        )
