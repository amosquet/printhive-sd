"""Tests for automatic queue dispatch and telemetry worker."""

from __future__ import annotations

from hashlib import sha256
from uuid import uuid4

import pytest

from backend import dispatch_worker, printer_gateway
from backend.db import apply_drizzle_migrations, open_db
from backend.operator_api import _utc_iso, seed_operator_defaults
from backend.printers.base import Telemetry, UploadResult


@pytest.fixture
def dispatch_db(tmp_path):
    db_path = tmp_path / "dispatch_worker_test.db"
    url = f"file:{db_path}"
    apply_drizzle_migrations(url)
    now = _utc_iso()
    with open_db(url) as db:
        seed_operator_defaults(db)
        db.execute(
            """INSERT INTO printers
                   (id, name, model_key, manufacturer, bed_x_mm, bed_y_mm, bed_z_mm, status, updated_at)
               VALUES ('one', 'Prusa Core ONE (one)', 'prusa-core-one+', 'Prusa Research',
                       250, 220, 270, 'available', ?)""",
            (now,),
        )
        db.execute(
            """INSERT INTO printer_connections
                   (printer_id, provider, transport, config, credentials, enabled, updated_at)
               VALUES ('one', 'prusa_link', 'direct', '{"base_url":"http://127.0.0.1"}',
                       '{"api_key":"k"}', 1, ?)""",
            (now,),
        )
    return url


def _insert_submission_with_slice(
    db_url: str,
    *,
    title: str,
    approval_status: str,
) -> tuple[str, str]:
    sub_id = str(uuid4())
    part_id = str(uuid4())
    now = _utc_iso()
    stl = b"solid x\nendsolid x\n"
    with open_db(db_url) as db:
        db.execute(
            """INSERT INTO print_submissions
                   (id, title, email, notes, request_hash, status, approval_status, priority,
                    created_at, updated_at)
               VALUES (?, ?, 'student@purdue.edu', '', ?, 'submitted', ?, 0, ?, ?)""",
            (sub_id, title, sha256(sub_id.encode()).hexdigest(), approval_status, now, now),
        )
        db.execute(
            """INSERT INTO print_submission_parts
                   (id, submission_id, position, filename, file_size_bytes, file_sha256, model,
                    profile, material, color, supports, units, scale_percent, copies, mirror,
                    rotation, lifecycle_status, created_at)
               VALUES (?, ?, 1, 'part.stl', ?, ?, ?, 'standard', 'PLA', 'black', 'operator',
                       'mm', 100, 1, 0, '[1,0,0,0,1,0,0,0,1]', 'submitted', ?)""",
            (part_id, sub_id, len(stl), sha256(stl).hexdigest(), stl, now),
        )
        db.execute(
            """INSERT INTO part_slices
                   (id, part_id, printer_model_key, status, gcode, gcode_sha256,
                    duration_s, filament_mm, created_at, updated_at)
               VALUES (?, ?, 'prusa-core-one+', 'completed', ?, ?, 1200.0, 2500.0, ?, ?)""",
            (
                str(uuid4()),
                part_id,
                b"; GCODE",
                sha256(b"; GCODE").hexdigest(),
                now,
                now,
            ),
        )
    return sub_id, part_id


def test_tick_once_dispatches_only_approved_and_avoids_double_dispatch(dispatch_db, monkeypatch):
    _pending_id, _ = _insert_submission_with_slice(
        dispatch_db, title="Pending Part", approval_status="pending"
    )
    approved_id, approved_part = _insert_submission_with_slice(
        dispatch_db, title="Approved Part", approval_status="approved"
    )

    uploads: list[tuple[str, bytes, bool]] = []

    class FakeAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            uploads.append((filename, gcode, start_print))
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "refresh_printer",
        lambda _pid, _url, auth_token=None: Telemetry(state="available"),
    )
    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: FakeAdapter(),
    )

    first = dispatch_worker.tick_once(dispatch_db)
    assert len(first) == 1
    assert first[0]["submission_id"] == approved_id
    assert first[0]["printer_id"] == "one"
    assert len(uploads) == 1
    assert uploads[0][2] is True

    # Second tick must not double-dispatch while printer is printing.
    second = dispatch_worker.tick_once(dispatch_db)
    assert second == []
    assert len(uploads) == 1

    with open_db(dispatch_db) as db:
        sub_status = db.execute(
            "SELECT status FROM print_submissions WHERE id = ?", (approved_id,)
        ).fetchone()[0]
        assert sub_status == "printing"
        part_status = db.execute(
            "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?", (approved_part,)
        ).fetchone()[0]
        assert part_status == "printing"
        printer_row = db.execute(
            "SELECT status, active_batch_id FROM printers WHERE id = 'one'"
        ).fetchone()
        assert printer_row[0] == "printing"
        assert printer_row[1] == first[0]["batch_id"]


def test_worker_does_not_dispatch_using_stale_available_telemetry(dispatch_db, monkeypatch):
    _insert_submission_with_slice(
        dispatch_db, title="Approved job", approval_status="approved"
    )
    monkeypatch.setattr(printer_gateway, "refresh_printer", lambda *args, **kwargs: None)

    def unexpected_adapter(*args, **kwargs):
        pytest.fail("Opened a printer adapter after telemetry refresh failed")

    monkeypatch.setattr(printer_gateway, "get_adapter_for_printer", unexpected_adapter)
    assert dispatch_worker.tick_once(dispatch_db) == []


def test_dispatch_worker_dispatches_all_parts_of_multipart_submission(dispatch_db, monkeypatch):
    sub_id, part1_id = _insert_submission_with_slice(
        dispatch_db, title="Two-Part Assembly", approval_status="approved"
    )
    part2_id = str(uuid4())
    now = _utc_iso()
    stl = b"solid y\nendsolid y\n"
    with open_db(dispatch_db) as db:
        db.execute(
            """INSERT INTO print_submission_parts
                   (id, submission_id, position, filename, file_size_bytes, file_sha256, model,
                    profile, material, color, supports, units, scale_percent, copies, mirror,
                    rotation, lifecycle_status, created_at)
               VALUES (?, ?, 2, 'part2.stl', ?, ?, ?, 'standard', 'PLA', 'black', 'operator',
                       'mm', 100, 1, 0, '[1,0,0,0,1,0,0,0,1]', 'submitted', ?)""",
            (part2_id, sub_id, len(stl), sha256(stl).hexdigest(), stl, now),
        )
        db.execute(
            """INSERT INTO part_slices
                   (id, part_id, printer_model_key, status, gcode, gcode_sha256,
                    duration_s, filament_mm, created_at, updated_at)
               VALUES (?, ?, 'prusa-core-one+', 'completed', ?, ?, 900.0, 1800.0, ?, ?)""",
            (
                str(uuid4()),
                part2_id,
                b"; GCODE 2",
                sha256(b"; GCODE 2").hexdigest(),
                now,
                now,
            ),
        )
        db.commit()

    uploaded: list[str] = []

    class FakeAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            uploaded.append(filename)
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: FakeAdapter(),
    )

    first = dispatch_worker.dispatch_next_for_printer(dispatch_db, "one")
    assert first is not None
    assert len(uploaded) == 1
    with open_db(dispatch_db) as db:
        assert (
            db.execute("SELECT status FROM print_submissions WHERE id = ?", (sub_id,)).fetchone()[0]
            == "queued"
        )
        # Simulate printer finishing first part and becoming available again.
        db.execute("UPDATE printers SET status = 'available', active_batch_id = NULL WHERE id = 'one'")
        db.commit()

    second = dispatch_worker.dispatch_next_for_printer(dispatch_db, "one")
    assert second is not None
    assert len(uploaded) == 2
    assert uploaded[0].startswith("part_")
    assert uploaded[1].startswith("part2_")
    with open_db(dispatch_db) as db:
        assert (
            db.execute("SELECT status FROM print_submissions WHERE id = ?", (sub_id,)).fetchone()[0]
            == "printing"
        )
        dispatched_parts = {
            r[0]
            for r in db.execute(
                "SELECT part_id FROM dispatch_batch_items WHERE part_id IN (?, ?)",
                (part1_id, part2_id),
            ).fetchall()
        }
        assert dispatched_parts == {part1_id, part2_id}


def test_dispatch_next_claims_part_lifecycle_atomically(dispatch_db, monkeypatch):
    """The worker claims lifecycle_status='queued' before upload, skips claimed
    parts, and restores 'submitted' when the upload fails."""
    sub_id, part_id = _insert_submission_with_slice(
        dispatch_db, title="Claimed Part", approval_status="approved"
    )

    lifecycle_at_upload: list[str] = []

    class FakeAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            with open_db(dispatch_db) as db:
                row = db.execute(
                    "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?",
                    (part_id,),
                ).fetchone()
                lifecycle_at_upload.append(row[0])
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: FakeAdapter(),
    )

    result = dispatch_worker.dispatch_next_for_printer(dispatch_db, "one")
    assert result is not None and result["submission_id"] == sub_id
    assert lifecycle_at_upload == ["queued"]

    # A part already claimed ('queued') by a concurrent caller is skipped.
    with open_db(dispatch_db) as db:
        db.execute(
            "UPDATE print_submission_parts SET lifecycle_status = 'queued' WHERE id = ?",
            (part_id,),
        )
    assert dispatch_worker.dispatch_next_for_printer(dispatch_db, "one") is None

    # A 'requeued' part (failed print requeued for retry) is re-dispatchable.
    with open_db(dispatch_db) as db:
        db.execute("UPDATE dispatch_batches SET state = 'canceled'")
        db.execute(
            "UPDATE print_submission_parts SET lifecycle_status = 'requeued' WHERE id = ?",
            (part_id,),
        )
        db.execute(
            "UPDATE printers SET status = 'available', active_batch_id = NULL WHERE id = 'one'"
        )
        db.execute(
            "UPDATE print_submissions SET status = 'submitted' WHERE id = ?", (sub_id,)
        )
    assert dispatch_worker.dispatch_next_for_printer(dispatch_db, "one") is not None

    # A 'needs_student_action' part is never a candidate.
    with open_db(dispatch_db) as db:
        db.execute("UPDATE dispatch_batches SET state = 'canceled'")
        db.execute(
            "UPDATE print_submission_parts SET lifecycle_status = 'needs_student_action' WHERE id = ?",
            (part_id,),
        )
        db.execute(
            "UPDATE printers SET status = 'available', active_batch_id = NULL WHERE id = 'one'"
        )
        db.execute(
            "UPDATE print_submissions SET status = 'submitted' WHERE id = ?", (sub_id,)
        )
    assert dispatch_worker.dispatch_next_for_printer(dispatch_db, "one") is None

    # On upload failure the claim is restored to 'submitted'.
    with open_db(dispatch_db) as db:
        db.execute(
            "UPDATE print_submission_parts SET lifecycle_status = 'submitted' WHERE id = ?",
            (part_id,),
        )
        db.execute(
            "UPDATE printers SET status = 'available', active_batch_id = NULL WHERE id = 'one'"
        )
        db.execute(
            "UPDATE print_submissions SET status = 'submitted' WHERE id = ?", (sub_id,)
        )
        # Clear the batch created by the first dispatch so the part is a
        # candidate again.
        db.execute("UPDATE dispatch_batches SET state = 'canceled'")

    class FailingAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            raise RuntimeError("printer offline")

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: FailingAdapter(),
    )
    with pytest.raises(RuntimeError):
        dispatch_worker.dispatch_next_for_printer(dispatch_db, "one")
    with open_db(dispatch_db) as db:
        row = db.execute(
            "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?", (part_id,)
        ).fetchone()
        printer = db.execute(
            "SELECT status, active_batch_id FROM printers WHERE id = 'one'"
        ).fetchone()
    assert row[0] == "submitted"
    assert printer[0] == "available" and printer[1] is None


def test_dispatch_filename_includes_part_id_to_avoid_collisions(dispatch_db, monkeypatch):
    """Two parts with the same stem must upload under distinct filenames."""
    sub_id, part_a = _insert_submission_with_slice(
        dispatch_db, title="Twin Parts", approval_status="approved"
    )
    # second part in the same submission, same filename stem
    now = _utc_iso()
    part_b = str(uuid4())
    with open_db(dispatch_db) as db:
        db.execute(
            """INSERT INTO print_submission_parts
               (id, submission_id, position, filename, file_size_bytes, file_sha256, model,
                profile, material, color, supports, units, scale_percent, copies, mirror,
                rotation, lifecycle_status, created_at)
               VALUES (?, ?, 2, 'part.stl', 8, 'x', ?, 'standard', 'PLA', 'black', 'operator',
                       'mm', 100, 1, 0, '[1,0,0,0,1,0,0,0,1]', 'submitted', ?)""",
            (part_b, sub_id, "m", now),
        )
        db.execute(
            """INSERT INTO part_slices
               (id, part_id, printer_model_key, status, gcode, gcode_sha256,
                duration_s, filament_mm, created_at, updated_at)
               VALUES (?, ?, 'prusa-core-one+', 'completed', ?, ?, 1200.0, 2500.0, ?, ?)""",
            (str(uuid4()), part_b, b"; G2", sha256(b"; G2").hexdigest(), now, now),
        )

    uploaded: list[str] = []

    class FakeAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            uploaded.append(filename)
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: FakeAdapter(),
    )
    first = dispatch_worker.dispatch_next_for_printer(dispatch_db, "one")
    assert first is not None
    with open_db(dispatch_db) as db:
        db.execute("UPDATE dispatch_batches SET state = 'canceled'")
        db.execute("UPDATE printers SET status = 'available', active_batch_id = NULL WHERE id = 'one'")
    second = dispatch_worker.dispatch_next_for_printer(dispatch_db, "one")
    assert second is not None
    assert len(uploaded) == 2
    assert uploaded[0] != uploaded[1]
    assert part_a[:8] in uploaded[0] or part_b[:8] in uploaded[0]
