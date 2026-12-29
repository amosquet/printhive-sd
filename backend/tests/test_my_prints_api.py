"""Tests for GET /api/my-prints print status tracking endpoint."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.db import apply_drizzle_migrations, open_db
from backend.operator_api import _digest_hex, _utc_iso, seed_operator_defaults
from backend.submissions import create_app


@pytest.fixture
def my_prints_db(tmp_path, monkeypatch, seed_test_printers):
    db_path = tmp_path / "my_prints_test.db"
    url = f"file:{db_path}"
    apply_drizzle_migrations(url)
    monkeypatch.setenv("TURSO_DATABASE_URL", url)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with open_db(url) as db:
        seed_operator_defaults(db)
        seed_test_printers(db)
    return url


def _insert_submission(
    db,
    *,
    title: str,
    email: str,
    member_id: str | None = None,
    status: str = "submitted",
    cubby: str | None = None,
    created_at: str | None = None,
) -> tuple[str, str]:
    sub_id = str(uuid4())
    part_id = str(uuid4())
    ts = created_at or _utc_iso()
    db.execute(
        """INSERT INTO print_submissions
               (id, member_id, title, email, notes, request_hash, status, priority, cubby, created_at, updated_at)
           VALUES (?, ?, ?, ?, '', ?, ?, 0, ?, ?, ?)""",
        (
            sub_id,
            member_id,
            title,
            email,
            sha256(sub_id.encode()).hexdigest(),
            status,
            cubby,
            ts,
            ts,
        ),
    )
    db.execute(
        """INSERT INTO print_submission_parts
               (id, submission_id, position, filename, file_size_bytes,
                file_sha256, model, profile, material, color, supports,
                units, scale_percent, copies, mirror, rotation, created_at)
           VALUES (?, ?, 0, 'part.stl', 3, ?, ?, 'standard', 'PLA', 'black', 'operator',
                   'mm', 100, 2, 0, '[1,0,0,0,1,0,0,0,1]', ?)""",
        (
            part_id,
            sub_id,
            sha256(b"STL").hexdigest(),
            b"STL",
            ts,
        ),
    )
    return sub_id, part_id


def test_ids_require_authentication_and_return_lifecycle_states(my_prints_db, member_sign_in):
    base_time = datetime.now(UTC)
    with open_db(my_prints_db) as db:
        sub_submitted, _ = _insert_submission(
            db,
            title="Fresh upload",
            email="student@purdue.edu",
            created_at=_utc_iso(base_time - timedelta(minutes=6)),
        )
        sub_slicing, part_slicing = _insert_submission(
            db,
            title="Currently slicing",
            email="student@purdue.edu",
            created_at=_utc_iso(base_time - timedelta(minutes=5)),
        )
        db.execute(
            """INSERT INTO part_slices (id, part_id, printer_model_key, status)
               VALUES (?, ?, 'prusa-core-one+', 'processing')""",
            (str(uuid4()), part_slicing),
        )

        sub_queued, part_queued = _insert_submission(
            db,
            title="Sliced and ready",
            email="student@purdue.edu",
            created_at=_utc_iso(base_time - timedelta(minutes=4)),
        )
        db.execute(
            """INSERT INTO part_slices (id, part_id, printer_model_key, status, duration_s)
               VALUES (?, ?, 'prusa-core-one+', 'completed', 900.0)""",
            (str(uuid4()), part_queued),
        )

        sub_printing, part_printing = _insert_submission(
            db,
            title="Printing now",
            email="student@purdue.edu",
            created_at=_utc_iso(base_time - timedelta(minutes=3)),
        )
        slice_printing = str(uuid4())
        db.execute(
            """INSERT INTO part_slices (id, part_id, printer_model_key, status, duration_s)
               VALUES (?, ?, 'prusa-core-one+', 'completed', 1200.0)""",
            (slice_printing, part_printing),
        )
        batch_printing = str(uuid4())
        db.execute(
            """UPDATE printers
               SET status = 'printing', progress_pct = 62.4, telemetry = ?,
                   nozzle_temp_c = 211.5, bed_temp_c = 58.25
               WHERE id = 'prusa-core-one+'""",
            (json.dumps({"progress_pct": 62.4}),),
        )
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, submitted_at, started_at)
               VALUES (?, 'prusa-core-one+', 'prusa-core-one+', 'Batch', 'PLA', 'black',
                       'standard', 'printing', ?, ?)""",
            (batch_printing, _utc_iso(), _utc_iso()),
        )
        db.execute(
            """INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index, part_slice_id)
               VALUES (?, ?, 0, ?)""",
            (batch_printing, part_printing, slice_printing),
        )

        sub_ready, part_ready = _insert_submission(
            db,
            title="Cleared to cubby",
            email="student@purdue.edu",
            created_at=_utc_iso(base_time - timedelta(minutes=2)),
        )
        slice_ready = str(uuid4())
        db.execute(
            """INSERT INTO part_slices (id, part_id, printer_model_key, status, duration_s)
               VALUES (?, ?, 'bambu-h2d-pro', 'completed', 600.0)""",
            (slice_ready, part_ready),
        )
        batch_ready = str(uuid4())
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, submitted_at, finished_at)
               VALUES (?, 'bambu-h2d-pro', 'bambu-h2d-pro', 'Ready batch', 'PLA', 'black',
                       'standard', 'completed', ?, ?)""",
            (batch_ready, _utc_iso(), _utc_iso()),
        )
        db.execute(
            """INSERT INTO dispatch_batch_items
                   (batch_id, part_id, copy_index, part_slice_id, outcome, cubby_code)
               VALUES (?, ?, 0, ?, 'success', 'A-03')""",
            (batch_ready, part_ready, slice_ready),
        )

        sub_failed, part_failed = _insert_submission(
            db,
            title="Broken mesh",
            email="student@purdue.edu",
            created_at=_utc_iso(base_time - timedelta(minutes=1)),
        )
        db.execute(
            """INSERT INTO part_slices (id, part_id, printer_model_key, status, error)
               VALUES (?, ?, 'prusa-core-one+', 'failed', 'Non-manifold geometry')""",
            (str(uuid4()), part_failed),
        )

    with TestClient(create_app()) as client:
        empty = client.get("/api/my-prints")
        assert empty.status_code == 200
        assert empty.json() == {"prints": []}

        ids_param = f"{sub_submitted},{sub_slicing},{sub_queued},{sub_printing},{sub_ready},{sub_failed}"
        assert client.get(f"/api/my-prints?ids={ids_param}").json() == {"prints": []}
        member_sign_in(my_prints_db, client)
        res = client.get(f"/api/my-prints?ids={ids_param}")
        assert res.status_code == 200
        by_id = {p["id"]: p for p in res.json()["prints"]}
        assert by_id[sub_submitted]["status"] == "submitted"
        assert by_id[sub_slicing]["status"] == "slicing"
        assert by_id[sub_queued]["status"] == "queued"
        assert by_id[sub_queued]["slice_status"] == "ready"
        assert by_id[sub_queued]["est_duration_seconds"] == 1800
        assert by_id[sub_printing]["status"] == "printing"
        assert by_id[sub_printing]["progress"] == 62
        assert by_id[sub_printing]["nozzle_temp_c"] == 211.5
        assert by_id[sub_printing]["bed_temp_c"] == 58.25
        assert by_id[sub_submitted]["nozzle_temp_c"] is None
        assert by_id[sub_printing]["printer"] == "Prusa Core ONE+"
        assert by_id[sub_ready]["status"] == "ready"
        assert by_id[sub_ready]["cubby"] == "A-03"
        assert by_id[sub_ready]["progress"] == 100
        assert by_id[sub_failed]["status"] == "failed"
        assert by_id[sub_failed]["slice_status"] == "failed"
        assert by_id[sub_failed]["slice_error"] == "Non-manifold geometry"


def test_authenticated_session_returns_member_submissions(my_prints_db):
    member_id = str(uuid4())
    session_token = "student-session-token"
    now_iso = _utc_iso()
    expires_iso = _utc_iso(datetime.now(UTC) + timedelta(hours=2))

    with open_db(my_prints_db) as db:
        db.execute(
            "INSERT INTO members (id, contact_email, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (member_id, "member@purdue.edu", now_iso, now_iso),
        )
        db.execute(
            """INSERT INTO member_identities
                   (provider, subject, member_id, display_name, verified_email, organizer, active)
               VALUES ('purduehackers', 'phid-sub-1', ?, 'Member', 'member@purdue.edu', 0, 1)""",
            (member_id,),
        )
        db.execute(
            """INSERT INTO member_sessions
                   (token_hash, provider, subject, organizer, expires_at, created_at)
               VALUES (?, 'purduehackers', 'phid-sub-1', 0, ?, ?)""",
            (_digest_hex(session_token), expires_iso, now_iso),
        )
        sub_owned, _ = _insert_submission(
            db,
            title="Member owned print",
            email="member@purdue.edu",
            member_id=member_id,
        )
        other_member = str(uuid4())
        db.execute("INSERT INTO members (id) VALUES (?)", (other_member,))
        linked_elsewhere, _ = _insert_submission(
            db, title="Linked elsewhere", email="member@purdue.edu", member_id=other_member
        )
        legacy_owned, _ = _insert_submission(
            db, title="Legacy owned", email=" Member@Purdue.edu "
        )
        unrelated, _ = _insert_submission(db, title="Unrelated", email="other@purdue.edu")

    with TestClient(create_app()) as client:
        client.cookies.set("printhive_operator", session_token)
        res = client.get("/api/my-prints")
        assert res.status_code == 200
        assert {p["id"] for p in res.json()["prints"]} == {sub_owned, legacy_owned}
        filtered = client.get(
            "/api/my-prints", params={"ids": f"{legacy_owned},{linked_elsewhere},{unrelated}"}
        )
        assert [p["id"] for p in filtered.json()["prints"]] == [legacy_owned]
        assert client.get("/api/my-prints?ids=invalid").json() == {"prints": []}


def test_my_print_camera_snapshot_returns_frame_when_printing(
    my_prints_db, monkeypatch, member_sign_in
) -> None:
    from backend import printer_gateway
    from backend.printers import CameraFrame

    with open_db(my_prints_db) as db:
        queued_sub, _ = _insert_submission(
            db, title="Queued Print", email="q@purdue.edu"
        )
        printing_sub, part_id = _insert_submission(
            db, title="Printing Print", email="p@purdue.edu"
        )
        slice_id = str(uuid4())
        db.execute(
            """INSERT INTO part_slices (id, part_id, printer_model_key, status, duration_s)
               VALUES (?, ?, 'prusa-core-one+', 'completed', 900.0)""",
            (slice_id, part_id),
        )
        batch_id = str(uuid4())
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, submitted_at, started_at)
               VALUES (?, 'prusa-core-one+', 'prusa-core-one+', 'Batch', 'PLA', 'black',
                       'standard', 'printing', ?, ?)""",
            (batch_id, _utc_iso(), _utc_iso()),
        )
        db.execute(
            """INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index, part_slice_id)
               VALUES (?, ?, 0, ?)""",
            (batch_id, part_id, slice_id),
        )

    monkeypatch.setattr(
        printer_gateway,
        "fetch_printer_camera_snapshot",
        lambda printer_id, db_url, auth_token=None: CameraFrame(
            content=b"\xff\xd8\xff\xe0jpeg",
            content_type="image/jpeg",
        ),
    )

    with TestClient(create_app()) as client:
        snapshot_url = f"/api/my-prints/{printing_sub}/camera/snapshot"
        assert client.get(snapshot_url).status_code == 401
        member_sign_in(my_prints_db, client, email="q@purdue.edu")
        other_token = client.cookies["printhive_operator"]
        assert client.get(snapshot_url).status_code == 403
        member_sign_in(my_prints_db, client, email="staff@purdue.edu", organizer=True)
        assert client.get(snapshot_url).status_code == 200

        missing = client.get("/api/my-prints/not-a-uuid/camera/snapshot")
        assert missing.status_code == 404

        client.cookies.set("printhive_operator", other_token)
        not_printing = client.get(f"/api/my-prints/{queued_sub}/camera/snapshot")
        assert not_printing.status_code == 204

        member_sign_in(my_prints_db, client, email="p@purdue.edu")
        owner_token = client.cookies["printhive_operator"]
        live = client.get(f"/api/my-prints/{printing_sub}/camera/snapshot")
        assert live.status_code == 200
        assert live.headers["content-type"].startswith("image/jpeg")
        assert live.content == b"\xff\xd8\xff\xe0jpeg"

    monkeypatch.setattr(
        printer_gateway,
        "fetch_printer_camera_snapshot",
        lambda printer_id, db_url, auth_token=None: None,
    )
    with TestClient(create_app()) as client:
        client.cookies.set("printhive_operator", owner_token)
        no_feed = client.get(f"/api/my-prints/{printing_sub}/camera/snapshot")
        assert no_feed.status_code == 204


def test_public_queue_returns_printing_and_queued_jobs_without_pii(
    my_prints_db,
) -> None:
    with open_db(my_prints_db) as db:
        queued_id, queued_part = _insert_submission(
            db, title="Queued Bracket", email="secret@purdue.edu"
        )
        db.execute(
            """INSERT INTO part_slices (id, part_id, printer_model_key, status, duration_s)
               VALUES (?, ?, 'prusa-core-one+', 'completed', 600.0)""",
            (str(uuid4()), queued_part),
        )
        _, printing_part = _insert_submission(
            db, title="Active Print", email="secret2@purdue.edu"
        )
        slice_id = str(uuid4())
        db.execute(
            """INSERT INTO part_slices (id, part_id, printer_model_key, status, duration_s)
               VALUES (?, ?, 'prusa-core-one+', 'completed', 1200.0)""",
            (slice_id, printing_part),
        )
        batch_id = str(uuid4())
        db.execute(
            """UPDATE printers SET status = 'printing', progress_pct = 35
               WHERE id = 'prusa-core-one+'"""
        )
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, duration_s, submitted_at, started_at)
               VALUES (?, 'prusa-core-one+', 'prusa-core-one+', 'Active Print', 'PLA', 'black',
                       'standard', 'printing', 1200.0, ?, ?)""",
            (batch_id, _utc_iso(), _utc_iso()),
        )
        db.execute(
            """INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index, part_slice_id)
               VALUES (?, ?, 0, ?)""",
            (batch_id, printing_part, slice_id),
        )

    with TestClient(create_app()) as client:
        res = client.get("/api/queue")
        assert res.status_code == 200
        data = res.json()
        assert len(data["printing"]) == 1
        assert data["printing"][0]["title"] == "Active Print"
        assert data["printing"][0]["progress"] == 35
        assert data["printing"][0]["id"] == sha256(f"batch:{batch_id}".encode()).hexdigest()[:12]
        assert len(data["queued"]) == 1
        assert data["queued"][0]["title"] == "Queued Bracket ×2"
        assert data["queued"][0]["id"] == sha256(f"submission:{queued_id}".encode()).hexdigest()[:12]
        assert "secret@purdue.edu" not in res.text
        assert "secret2@purdue.edu" not in res.text
        assert len(data["printers"]) >= 1


def test_member_can_delete_own_non_printing_submission(my_prints_db) -> None:
    member_id = str(uuid4())
    other_member_id = str(uuid4())
    session_token = "delete-session-token"
    csrf_token = "delete-csrf-token"
    now_iso = _utc_iso()
    expires_iso = _utc_iso(datetime.now(UTC) + timedelta(hours=2))

    with open_db(my_prints_db) as db:
        db.execute(
            "INSERT INTO members (id, contact_email, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (member_id, "owner@purdue.edu", now_iso, now_iso),
        )
        db.execute(
            "INSERT INTO members (id, contact_email, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (other_member_id, "other@purdue.edu", now_iso, now_iso),
        )
        db.execute(
            """INSERT INTO member_identities
                   (provider, subject, member_id, display_name, verified_email, organizer, active)
               VALUES ('purduehackers', 'phid-del-1', ?, 'Owner', 'owner@purdue.edu', 0, 1)""",
            (member_id,),
        )
        db.execute(
            """INSERT INTO member_sessions
                   (token_hash, provider, subject, organizer, csrf_hash, expires_at, created_at)
               VALUES (?, 'purduehackers', 'phid-del-1', 0, ?, ?, ?)""",
            (_digest_hex(session_token), _digest_hex(csrf_token), expires_iso, now_iso),
        )
        sub_queued, part_queued = _insert_submission(
            db,
            title="Queued Print",
            email="owner@purdue.edu",
            member_id=member_id,
        )
        slice_queued = str(uuid4())
        db.execute(
            """INSERT INTO part_slices (id, part_id, printer_model_key, status, duration_s)
               VALUES (?, ?, 'prusa-core-one+', 'completed', 600.0)""",
            (slice_queued, part_queued),
        )
        ready_batch = str(uuid4())
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, submitted_at, created_at, updated_at)
               VALUES (?, NULL, 'prusa-core-one+', 'Queued Print', 'PLA', 'black',
                       'standard', 'ready', ?, ?, ?)""",
            (ready_batch, now_iso, now_iso, now_iso),
        )
        db.execute(
            """INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index, part_slice_id)
               VALUES (?, ?, 0, ?)""",
            (ready_batch, part_queued, slice_queued),
        )

        sub_printing, part_printing = _insert_submission(
            db,
            title="Active Print",
            email="owner@purdue.edu",
            member_id=member_id,
            status="printing",
        )
        printing_batch = str(uuid4())
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, submitted_at, started_at, created_at, updated_at)
               VALUES (?, 'prusa-core-one+', 'prusa-core-one+', 'Active Print', 'PLA', 'black',
                       'standard', 'printing', ?, ?, ?, ?)""",
            (printing_batch, now_iso, now_iso, now_iso, now_iso),
        )
        db.execute(
            """INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index)
               VALUES (?, ?, 0)""",
            (printing_batch, part_printing),
        )

        sub_other, _ = _insert_submission(
            db,
            title="Other User Print",
            email="other@purdue.edu",
            member_id=other_member_id,
        )

    with TestClient(create_app()) as client:
        assert client.delete(f"/api/my-prints/{sub_queued}").status_code == 401

        client.cookies.set("printhive_operator", session_token)
        client.cookies.set("printhive_csrf", csrf_token)
        headers = {"X-CSRF-Token": csrf_token}

        assert client.delete(f"/api/my-prints/{sub_queued}").status_code == 403
        assert client.delete("/api/my-prints/not-a-uuid", headers=headers).status_code == 404
        assert client.delete(f"/api/my-prints/{uuid4()}", headers=headers).status_code == 404
        assert client.delete(f"/api/my-prints/{sub_other}", headers=headers).status_code == 403
        assert client.delete(f"/api/my-prints/{sub_printing}", headers=headers).status_code == 409

        deleted = client.delete(f"/api/my-prints/{sub_queued}", headers=headers)
        assert deleted.status_code == 200, deleted.text
        assert deleted.json() == {"ok": True, "deleted": sub_queued}

        remaining_ids = [p["id"] for p in client.get("/api/my-prints").json()["prints"]]
        assert sub_queued not in remaining_ids
        assert sub_printing in remaining_ids

    with open_db(my_prints_db) as db:
        assert db.execute("SELECT 1 FROM print_submissions WHERE id = ?", (sub_queued,)).fetchone() is None
        assert db.execute("SELECT 1 FROM print_submission_parts WHERE id = ?", (part_queued,)).fetchone() is None
        assert db.execute("SELECT 1 FROM dispatch_batches WHERE id = ?", (ready_batch,)).fetchone() is None
        audit = db.execute(
            "SELECT event_type FROM audit_events WHERE entity_type = 'submission' AND entity_id = ?",
            (sub_queued,),
        ).fetchone()
        assert audit == ("submission_deleted",)


def test_completed_part_not_stuck_as_printing_when_submission_status_stale(my_prints_db, member_sign_in) -> None:
    now_iso = _utc_iso()
    with open_db(my_prints_db) as db:
        sub_id, part_id = _insert_submission(
            db,
            title="cable clip",
            email="student@purdue.edu",
            status="printing",
        )
        db.execute(
            """UPDATE print_submission_parts
               SET lifecycle_status = 'ready_for_pickup', current_cubby_code = 'A-01'
               WHERE id = ?""",
            (part_id,),
        )
        batch_id = str(uuid4())
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, submitted_at, started_at, finished_at, cleared_at)
               VALUES (?, 'prusa-core-one+', 'prusa-core-one+', 'cable clip', 'PLA', 'black',
                       'standard', 'completed', ?, ?, ?, ?)""",
            (batch_id, now_iso, now_iso, now_iso, now_iso),
        )
        db.execute(
            """INSERT INTO dispatch_batch_items
                   (batch_id, part_id, copy_index, outcome, cubby_code)
               VALUES (?, ?, 0, 'success', 'A-01')""",
            (batch_id, part_id),
        )

    with TestClient(create_app()) as client:
        member_sign_in(my_prints_db, client)
        res = client.get(f"/api/my-prints?ids={sub_id}")
        assert res.status_code == 200
        item = res.json()["prints"][0]
        assert item["status"] == "ready"
        assert item["cubby"] == "A-01"
        assert item["progress"] == 100


def test_public_queue_falls_back_to_active_batch_filament_and_ignores_random_color(
    my_prints_db,
) -> None:
    now_iso = _utc_iso()
    batch_id = str(uuid4())
    with open_db(my_prints_db) as db:
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, submitted_at, started_at)
               VALUES (?, 'prusa-core-one+', 'prusa-core-one+', 'Active Print', 'PETG', 'random',
                       'standard', 'printing', ?, ?)""",
            (batch_id, now_iso, now_iso),
        )
        db.execute(
            """UPDATE printers
               SET status = 'printing', active_batch_id = ?, loaded_material = NULL, loaded_color = NULL
               WHERE id = 'prusa-core-one+'""",
            (batch_id,),
        )

    with TestClient(create_app()) as client:
        res = client.get("/api/queue")
        assert res.status_code == 200
        printer = next(
            p for p in res.json()["printers"] if p["id"] == "prusa-core-one+"
        )
        assert printer["loaded_material"] == "PETG"
        assert printer["loaded_color"] is None


def test_finished_awaiting_clearance_print_reports_100_percent(my_prints_db, member_sign_in):
    now_iso = _utc_iso(datetime.now(UTC))
    with open_db(my_prints_db) as db:
        sub_id, part_id = _insert_submission(
            db,
            title="Finished Plate",
            email="student@purdue.edu",
            created_at=now_iso,
        )
        slice_id = str(uuid4())
        db.execute(
            """INSERT INTO part_slices (id, part_id, printer_model_key, status, duration_s)
               VALUES (?, ?, 'prusa-core-one+', 'completed', 600.0)""",
            (slice_id, part_id),
        )
        batch_id = str(uuid4())
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, submitted_at, started_at, finished_at)
               VALUES (?, 'prusa-core-one+', 'prusa-core-one+', 'Finished Plate', 'PLA', 'black',
                       'standard', 'awaiting_clearance', ?, ?, ?)""",
            (batch_id, now_iso, now_iso, now_iso),
        )
        db.execute(
            """INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index, part_slice_id)
               VALUES (?, ?, 0, ?)""",
            (batch_id, part_id, slice_id),
        )
        db.execute(
            """UPDATE printers
               SET status = 'finished_needs_clearing', progress_pct = NULL, active_batch_id = ?
               WHERE id = 'prusa-core-one+'""",
            (batch_id,),
        )
        db.commit()

    with TestClient(create_app()) as client:
        member_sign_in(my_prints_db, client)
        res = client.get(f"/api/my-prints?ids={sub_id}")
        assert res.status_code == 200
        rec = res.json()["prints"][0]
        assert rec["progress"] == 100


def test_batched_submission_uses_batch_duration_seconds(my_prints_db, member_sign_in):
    now_iso = _utc_iso(datetime.now(UTC))
    with open_db(my_prints_db) as db:
        sub_id, part_id = _insert_submission(
            db,
            title="Batched Part",
            email="student@purdue.edu",
            created_at=now_iso,
        )
        slice_id = str(uuid4())
        db.execute(
            """INSERT INTO part_slices (id, part_id, printer_model_key, status, duration_s)
               VALUES (?, ?, 'prusa-core-one+', 'completed', 600.0)""",
            (slice_id, part_id),
        )
        batch_id = str(uuid4())
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, duration_s, submitted_at, started_at)
               VALUES (?, 'prusa-core-one+', 'prusa-core-one+', 'Batched Part (+1 more)',
                       'PLA', 'black', 'standard', 'printing', 3600.0, ?, ?)""",
            (batch_id, now_iso, now_iso),
        )
        db.execute(
            """INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index, part_slice_id)
               VALUES (?, ?, 0, ?)""",
            (batch_id, part_id, slice_id),
        )
        db.commit()

    with TestClient(create_app()) as client:
        member_sign_in(my_prints_db, client)
        res = client.get(f"/api/my-prints?ids={sub_id}")
        assert res.status_code == 200
        rec = res.json()["prints"][0]
        assert rec["est_duration_seconds"] == 3600


def test_delete_my_print_on_shared_ready_batch_resets_other_submission(my_prints_db, member_sign_in):
    now_iso = _utc_iso(datetime.now(UTC))
    with TestClient(create_app()) as client:
        owner_id = member_sign_in(my_prints_db, client, email="owner@purdue.edu")
        headers = {"X-CSRF-Token": client.headers["X-CSRF-Token"]}

        with open_db(my_prints_db) as db:
            sub_a, part_a = _insert_submission(
                db, title="Sub A", email="owner@purdue.edu", member_id=owner_id, status="queued"
            )
            sub_b, part_b = _insert_submission(
                db, title="Sub B", email="other@purdue.edu", status="queued"
            )
            db.execute(
                "UPDATE print_submission_parts SET lifecycle_status = 'queued' WHERE id IN (?, ?)",
                (part_a, part_b),
            )
            batch_id = str(uuid4())
            db.execute(
                """INSERT INTO dispatch_batches
                       (id, printer_id, printer_model_key, title, material, color,
                        profile, state, submitted_at, created_at, updated_at)
                   VALUES (?, NULL, 'prusa-core-one+', 'Shared Batch', 'PLA', 'black',
                           'standard', 'ready', ?, ?, ?)""",
                (batch_id, now_iso, now_iso, now_iso),
            )
            db.execute(
                "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index) VALUES (?, ?, 0), (?, ?, 0)",
                (batch_id, part_a, batch_id, part_b),
            )
            db.commit()

        deleted = client.delete(f"/api/my-prints/{sub_a}", headers=headers)
        assert deleted.status_code == 200, deleted.text

    with open_db(my_prints_db) as db:
        assert db.execute("SELECT 1 FROM dispatch_batches WHERE id = ?", (batch_id,)).fetchone() is None
        assert db.execute(
            "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?", (part_b,)
        ).fetchone() == ("submitted",)
        assert db.execute(
            "SELECT status FROM print_submissions WHERE id = ?", (sub_b,)
        ).fetchone() == ("submitted",)


def test_my_print_camera_snapshot_handles_command_error_and_sanitizes(
    my_prints_db, monkeypatch, member_sign_in
):
    from backend import printer_gateway
    from backend.printers import PrinterCommandError

    with open_db(my_prints_db) as db:
        sub_id, part_id = _insert_submission(db, title="Printing Cam", email="cam@purdue.edu")
        batch_id = str(uuid4())
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color,
                    profile, state, submitted_at, started_at)
               VALUES (?, 'prusa-core-one+', 'prusa-core-one+', 'Batch', 'PLA', 'black',
                       'standard', 'printing', ?, ?)""",
            (batch_id, _utc_iso(), _utc_iso()),
        )
        db.execute(
            "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index) VALUES (?, ?, 0)",
            (batch_id, part_id),
        )

    def fail_camera(_pid, _url, auth_token=None):
        raise PrinterCommandError("http://secret-lan:8080/internal-error")

    monkeypatch.setattr(printer_gateway, "fetch_printer_camera_snapshot", fail_camera)

    with TestClient(create_app()) as client:
        member_sign_in(my_prints_db, client, email="cam@purdue.edu")
        resp = client.get(f"/api/my-prints/{sub_id}/camera/snapshot")
        assert resp.status_code == 502
        assert "secret-lan" not in resp.text
        assert resp.json()["detail"] == "Camera feed is temporarily unavailable."


def test_derive_slice_summary_and_public_queue_slicing(my_prints_db):
    from backend.my_prints_api import _derive_slice_summary

    parts = [{"id": "p1", "copies": 1}]
    mixed_slices = [
        {"part_id": "p1", "status": "failed", "duration_s": None, "error": "boom"},
        {"part_id": "p1", "status": "completed", "duration_s": 300.0, "error": None},
    ]
    assert _derive_slice_summary(parts, mixed_slices) == ("ready", None, 300)

    all_failed = [
        {"part_id": "p1", "status": "failed", "duration_s": None, "error": "bad mesh"},
    ]
    assert _derive_slice_summary(parts, all_failed) == ("failed", "bad mesh", None)

    # Multi-part: one part completed, another failed all slices -> failed when not processing.
    multi_parts = [{"id": "p1", "copies": 1}, {"id": "p2", "copies": 1}]
    one_part_failed = [
        {"part_id": "p1", "status": "completed", "duration_s": 300.0, "error": None},
        {"part_id": "p2", "status": "failed", "duration_s": None, "error": "non-manifold"},
    ]
    assert _derive_slice_summary(multi_parts, one_part_failed) == ("failed", "non-manifold", None)

    one_part_failed_one_processing = one_part_failed + [
        {"part_id": "p2", "status": "processing", "duration_s": None, "error": None},
    ]
    assert _derive_slice_summary(multi_parts, one_part_failed_one_processing) == (
        "processing",
        None,
        None,
    )

    with open_db(my_prints_db) as db:
        slicing_id, _ = _insert_submission(
            db, title="Slicing Job", email="s@purdue.edu", status="slicing"
        )
        db.commit()
    with TestClient(create_app()) as client:
        res = client.get("/api/queue")
        assert res.status_code == 200
        ids = {item["id"] for item in res.json()["queued"]}
        assert sha256(f"submission:{slicing_id}".encode()).hexdigest()[:12] in ids


def test_delete_my_print_shared_ready_batch_ignores_completed_and_restores_requeued(
    my_prints_db, member_sign_in, monkeypatch
):
    monkeypatch.setenv("FRONTEND_ORIGINS", "http://testserver")
    now = _utc_iso()
    done_batch_id = str(uuid4())
    ready_batch_id = str(uuid4())
    with open_db(my_prints_db) as db:
        sub_a, part_a = _insert_submission(
            db, title="Delete A", email="owner@purdue.edu", status="queued"
        )
        sub_b, part_b = _insert_submission(
            db, title="Keep B", email="other@purdue.edu", status="queued"
        )
        db.execute(
            "UPDATE print_submission_parts SET copies = 2, retry_count = 1, lifecycle_status = 'queued' WHERE id = ?",
            (part_b,),
        )
        db.execute("UPDATE print_submission_parts SET lifecycle_status = 'queued' WHERE id = ?", (part_a,))
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color, profile,
                    state, initial_priority, submitted_at, created_at, updated_at)
               VALUES (?, NULL, 'prusa-core-one+', 'Completed Copy', 'PLA', 'black', 'standard',
                       'completed', 0, ?, ?, ?)""",
            (done_batch_id, now, now, now),
        )
        db.execute(
            "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index, outcome) VALUES (?, ?, 0, 'success')",
            (done_batch_id, part_b),
        )
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color, profile,
                    state, initial_priority, submitted_at, created_at, updated_at)
               VALUES (?, NULL, 'prusa-core-one+', 'Shared Ready', 'PLA', 'black', 'standard',
                       'ready', 0, ?, ?, ?)""",
            (ready_batch_id, now, now, now),
        )
        db.execute(
            "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index) VALUES (?, ?, 0), (?, ?, 1)",
            (ready_batch_id, part_a, ready_batch_id, part_b),
        )
        db.commit()

    with TestClient(create_app()) as client:
        member_sign_in(my_prints_db, client, email="owner@purdue.edu")
        resp = client.delete(
            f"/api/my-prints/{sub_a}",
            headers={"X-CSRF-Token": client.headers["X-CSRF-Token"], "Origin": "http://testserver"},
        )
        assert resp.status_code == 200, resp.text

    with open_db(my_prints_db) as db:
        assert db.execute(
            "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?", (part_b,)
        ).fetchone() == ("requeued",)
        assert db.execute(
            "SELECT status FROM print_submissions WHERE id = ?", (sub_b,)
        ).fetchone() == ("queued",)
