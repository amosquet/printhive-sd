"""Submission-to-scheduling regression tests against local Turso / libSQL."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from fixture_slicer import fixture_slice_stl

from backend.batching.gcode import parse_gcode
from backend.db import apply_drizzle_migrations, open_db
from backend.priority_scheduling import PriorityPolicy, StaffShift
from backend.slice_worker import _utc_iso, eligibility, process_one
from backend.submissions import create_app


@pytest.fixture
def turso_local_db(tmp_path, monkeypatch):
    db_path = tmp_path / "test_slice_worker.db"
    url = f"file:{db_path}"
    apply_drizzle_migrations(url)
    monkeypatch.setenv("TURSO_DATABASE_URL", url)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    return url


def _submit(client: TestClient, db_url: str, sign_in, filename: str, model: bytes):
    sign_in(db_url, client)
    request_id = uuid4()
    details = {
        "id": str(request_id),
        "title": "Integration print",
        "email": "student@purdue.edu",
        "notes": "",
        "parts": [
            {
                "profile": "standard",
                "material": "PLA",
                "color": "White",
                "supports": "operator",
                "supportAngle": None,
                "units": "mm",
                "scalePercent": 100,
                "copies": 1,
                "mirror": False,
                "rotation": [1, 0, 0, 0, 1, 0, 0, 0, 1],
            }
        ],
    }

    def post():
        return client.post(
            "/api/prints",
            data={"submission": json.dumps(details)},
            files=[("models", (filename, model))],
        )

    response = post()
    assert response.status_code == 201, response.text
    assert response.json()["id"] == str(request_id)
    return request_id, post


def _fixture_slicer(src, out, **_settings):
    return fixture_slice_stl(src, out)


def test_upload_slice_and_schedule(turso_local_db, member_sign_in):
    model = (Path(__file__).parent / "stl" / "cube_20mm.stl").read_bytes()
    with TestClient(create_app()) as client:
        request_id, retry = _submit(client, turso_local_db, member_sign_in, "cube.stl", model)
        assert retry().status_code == 201

    calls = []

    def slicer(src, out, **settings):
        calls.append(settings)
        return _fixture_slicer(src, out, **settings)

    assert process_one(turso_local_db, "prusa-mk4", slicer=slicer) == request_id
    assert process_one(turso_local_db, "prusa-mk4", slicer=slicer) is None
    assert len(calls) == 1

    with open_db(turso_local_db) as db:
        rows = db.execute(
            """SELECT ps.status, ps.printer_model_key, ps.duration_s, ps.gcode,
                      ps.gcode_sha256, ps.footprint_min_x, ps.footprint_min_y,
                      ps.footprint_max_x, ps.footprint_max_y, ps.layer_count,
                      p.bbox_x_mm, p.bbox_y_mm, p.bbox_z_mm
               FROM part_slices ps
               JOIN print_submission_parts p ON p.id = ps.part_id
               WHERE p.submission_id = ?""",
            (str(request_id),),
        ).fetchall()
    assert len(rows) == 1
    (
        status,
        printer,
        duration,
        gcode,
        gcode_sha,
        min_x,
        min_y,
        max_x,
        max_y,
        layer_count,
        bbox_x,
        bbox_y,
        bbox_z,
    ) = rows[0]
    parsed = parse_gcode(bytes(gcode).decode("utf-8"))
    assert status == "completed"
    assert printer == "prusa-mk4"
    assert duration == pytest.approx(parsed.duration_s)
    assert gcode_sha == sha256(bytes(gcode)).hexdigest()
    assert (min_x, min_y, max_x, max_y) == pytest.approx(parsed.footprint)
    assert layer_count == len(parsed.layers)
    assert (bbox_x, bbox_y, bbox_z) == pytest.approx((20.0, 20.0, 20.0))

    now = datetime.now(UTC) + timedelta(seconds=1)
    policy = PriorityPolicy(0)
    long_shift = [
        StaffShift(now - timedelta(seconds=1), now + timedelta(seconds=duration + 1))
    ]
    short_shift = [
        StaffShift(now - timedelta(seconds=1), now + timedelta(seconds=duration))
    ]
    # Pending submissions must not enter scheduling before operator approval.
    assert eligibility(turso_local_db, "prusa-mk4", long_shift, now=now, policy=policy) == ()
    with open_db(turso_local_db) as db:
        db.execute(
            "UPDATE print_submissions SET approval_status = 'approved' WHERE id = ?",
            (str(request_id),),
        )
        db.commit()
    eligible = eligibility(turso_local_db, "prusa-mk4", long_shift, now=now, policy=policy)
    assert [job.job_id for job in eligible] == [str(request_id)]
    assert eligible[0].duration_s == pytest.approx(duration)
    assert eligibility(turso_local_db, "prusa-mk4", short_shift, now=now, policy=policy) == ()
    assert eligibility(turso_local_db, "bambu-x1c", long_shift, now=now, policy=policy) == ()


def test_unsupported_submission_stays_ineligible(turso_local_db, member_sign_in):
    with TestClient(create_app()) as client:
        request_id, _ = _submit(client, turso_local_db, member_sign_in, "part.obj", b"v 0 0 0\n")
    assert process_one(turso_local_db, "prusa-mk4", slicer=_fixture_slicer) == request_id
    with open_db(turso_local_db) as db:
        status, duration, gcode = db.execute(
            """SELECT ps.status, ps.duration_s, ps.gcode
               FROM part_slices ps
               JOIN print_submission_parts p ON p.id = ps.part_id
               WHERE p.submission_id = ?""",
            (str(request_id),),
        ).fetchone()
    assert status == "failed"
    assert duration is None and gcode is None
    now = datetime.now(UTC) + timedelta(seconds=1)
    shifts = [StaffShift(now - timedelta(minutes=1), now + timedelta(days=1))]
    assert eligibility(turso_local_db, "prusa-mk4", shifts, now=now, policy=PriorityPolicy(0)) == ()


def test_malformed_stl_fails_before_slicing(turso_local_db, member_sign_in):
    with TestClient(create_app()) as client:
        request_id, _ = _submit(client, turso_local_db, member_sign_in, "broken.stl", b"not an STL")

    calls = []

    def slicer(src, out, **settings):
        calls.append(src)
        return _fixture_slicer(src, out, **settings)

    assert process_one(turso_local_db, "prusa-mk4", slicer=slicer) == request_id
    assert not calls
    with open_db(turso_local_db) as db:
        row = db.execute(
            """SELECT ps.status, ps.duration_s, ps.gcode
               FROM part_slices ps
               JOIN print_submission_parts p ON p.id = ps.part_id
               WHERE p.submission_id = ?""",
            (str(request_id),),
        ).fetchone()
    assert row == ("failed", None, None)
    now = datetime.now(UTC) + timedelta(seconds=1)
    shifts = [StaffShift(now - timedelta(minutes=1), now + timedelta(days=1))]
    assert eligibility(turso_local_db, "prusa-mk4", shifts, now=now, policy=PriorityPolicy(0)) == ()
    assert process_one(turso_local_db, "prusa-mk4", slicer=slicer) is None


def test_expired_claim_is_retried(turso_local_db, member_sign_in):
    model = (Path(__file__).parent / "stl" / "cube_20mm.stl").read_bytes()
    with TestClient(create_app()) as client:
        request_id, _ = _submit(client, turso_local_db, member_sign_in, "cube.stl", model)
    expired = _utc_iso(datetime.now(UTC) - timedelta(seconds=5))
    with open_db(turso_local_db) as db:
        part_id = db.execute(
            "SELECT id FROM print_submission_parts WHERE submission_id = ?",
            (str(request_id),),
        ).fetchone()[0]
        db.execute(
            """INSERT INTO part_slices
                   (id, part_id, printer_model_key, status, claim_token, lease_until,
                    attempts, created_at, updated_at)
               VALUES (?, ?, 'prusa-mk4', 'processing', ?, ?, 1, ?, ?)""",
            (str(uuid4()), part_id, str(uuid4()), expired, expired, expired),
        )
    assert process_one(turso_local_db, "prusa-mk4", slicer=_fixture_slicer) == request_id
    with open_db(turso_local_db) as db:
        status, attempts, duration = db.execute(
            "SELECT status, attempts, duration_s FROM part_slices WHERE part_id = ?",
            (part_id,),
        ).fetchone()
    assert (status, attempts) == ("completed", 2)
    assert duration > 0
    assert process_one(turso_local_db, "prusa-mk4", slicer=_fixture_slicer) is None


def test_backfills_existing_upload_idempotently(turso_local_db, member_sign_in):
    model = (Path(__file__).parent / "stl" / "cube_20mm.stl").read_bytes()
    with TestClient(create_app()) as client:
        request_id, _ = _submit(client, turso_local_db, member_sign_in, "cube.stl", model)
    with open_db(turso_local_db) as db:
        assert db.execute("SELECT count(*) FROM part_slices").fetchone()[0] == 0
    assert process_one(turso_local_db, "prusa-mk4", slicer=_fixture_slicer) == request_id
    with open_db(turso_local_db) as db:
        rows = db.execute(
            """SELECT p.submission_id, ps.status, ps.attempts
               FROM part_slices ps
               JOIN print_submission_parts p ON p.id = ps.part_id"""
        ).fetchall()
    assert rows == [(str(request_id), "completed", 1)]


def test_duration_without_extrusion_is_not_eligible(turso_local_db, member_sign_in):
    model = (Path(__file__).parent / "stl" / "cube_20mm.stl").read_bytes()
    with TestClient(create_app()) as client:
        request_id, _ = _submit(client, turso_local_db, member_sign_in, "cube.stl", model)

    def travel_only_slicer(src, out, **settings):
        out.mkdir()
        output = out / "plate_1.gcode"
        output.write_text(";LAYER_CHANGE\n;Z:0.2\nG1 X1 Y1\n; estimated printing time = 2m\n")
        return output

    assert process_one(turso_local_db, "prusa-mk4", slicer=travel_only_slicer) == request_id
    with open_db(turso_local_db) as db:
        row = db.execute(
            """SELECT ps.status, ps.gcode, ps.duration_s, ps.error
               FROM part_slices ps
               JOIN print_submission_parts p ON p.id = ps.part_id
               WHERE p.submission_id = ?""",
            (str(request_id),),
        ).fetchone()
    assert row == ("failed", None, None, "slicer output has no extrusion footprint")
