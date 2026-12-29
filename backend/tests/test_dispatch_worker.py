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


def test_dispatch_worker_merges_multipart_and_multicopy_and_requeues_failed_copy(
    dispatch_db, monkeypatch, tmp_path
) -> None:
    from pathlib import Path

    from fixture_slicer import fixture_slice_stl

    from backend.batching.gcode import parse_gcode
    from backend.printers.base import UploadResult

    stl_path = Path(__file__).resolve().parent / "stl" / "cube_20mm.stl"
    gcode_path = fixture_slice_stl(stl_path, tmp_path / "out")
    gcode_bytes = gcode_path.read_bytes()
    parsed = parse_gcode(gcode_bytes.decode("utf-8"))

    _sub_id, part_id = _insert_submission_with_slice(
        dispatch_db, title="Multi Copy Box", approval_status="approved"
    )
    with open_db(dispatch_db) as db:
        db.execute("UPDATE print_submission_parts SET copies = 2 WHERE id = ?", (part_id,))
        db.execute(
            """UPDATE part_slices
               SET gcode = ?, gcode_sha256 = ?, duration_s = ?, filament_mm = ?,
                   footprint_min_x = ?, footprint_min_y = ?, footprint_max_x = ?, footprint_max_y = ?,
                   layer_count = ?
               WHERE part_id = ?""",
            (
                gcode_bytes,
                sha256(gcode_bytes).hexdigest(),
                float(parsed.duration_s or 120.0),
                float(parsed.filament_mm or 500.0),
                *parsed.footprint,
                len(parsed.layers),
                part_id,
            ),
        )
        db.commit()

    uploaded_payloads: list[bytes] = []

    class FakeAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            uploaded_payloads.append(gcode)
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: FakeAdapter(),
    )

    res = dispatch_worker.dispatch_next_for_printer(dispatch_db, "one")
    assert res is not None
    assert res["item_count"] == 2
    assert len(uploaded_payloads) == 1
    assert b"M486 T2" in uploaded_payloads[0]

    with open_db(dispatch_db) as db:
        items = db.execute(
            """SELECT copy_index, placement_x_mm, placement_y_mm, width_mm, height_mm
               FROM dispatch_batch_items WHERE batch_id = ? ORDER BY copy_index""",
            (res["batch_id"],),
        ).fetchall()
        assert len(items) == 2
        assert [row[0] for row in items] == [0, 1]
        assert all(row[3] > 0 and row[4] > 0 for row in items)
        # Simulate copy 0 succeeding and copy 1 failing (bed_adhesion -> requeued)
        db.execute("UPDATE dispatch_batches SET state = 'completed' WHERE id = ?", (res["batch_id"],))
        db.execute(
            "UPDATE dispatch_batch_items SET outcome = 'success', cubby_code = 'A-01' WHERE batch_id = ? AND copy_index = 0",
            (res["batch_id"],),
        )
        db.execute(
            "UPDATE dispatch_batch_items SET outcome = 'bed_adhesion' WHERE batch_id = ? AND copy_index = 1",
            (res["batch_id"],),
        )
        db.execute(
            "UPDATE print_submission_parts SET lifecycle_status = 'requeued' WHERE id = ?",
            (part_id,),
        )
        db.execute("UPDATE printers SET status = 'available', active_batch_id = NULL WHERE id = 'one'")
        db.commit()

    # Next tick must re-dispatch ONLY copy_index = 1
    res2 = dispatch_worker.dispatch_next_for_printer(dispatch_db, "one")
    assert res2 is not None
    assert res2["item_count"] == 1
    with open_db(dispatch_db) as db:
        items2 = db.execute(
            "SELECT copy_index FROM dispatch_batch_items WHERE batch_id = ?",
            (res2["batch_id"],),
        ).fetchall()
        assert [row[0] for row in items2] == [1]


def test_dispatch_worker_picks_up_unassigned_ready_batch(dispatch_db, monkeypatch) -> None:
    sub_id, part_id = _insert_submission_with_slice(
        dispatch_db, title="Pre-queued Print", approval_status="approved"
    )
    batch_id = str(uuid4())
    now = _utc_iso()
    with open_db(dispatch_db) as db:
        slice_id = db.execute(
            "SELECT id FROM part_slices WHERE part_id = ?", (part_id,)
        ).fetchone()[0]
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color, profile,
                    state, initial_priority, duration_s, merged_gcode, merged_gcode_sha256,
                    submitted_at, created_at, updated_at)
               VALUES (?, NULL, 'prusa-core-one+', 'Pre-queued Print', 'PLA', 'black', 'standard',
                       'ready', 0, 1200.0, ?, ?, ?, ?, ?)""",
            (batch_id, b"; READY GCODE", sha256(b"; READY GCODE").hexdigest(), now, now, now),
        )
        db.execute(
            "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index, part_slice_id) VALUES (?, ?, 0, ?)",
            (batch_id, part_id, slice_id),
        )
        db.execute("UPDATE print_submissions SET status = 'queued' WHERE id = ?", (sub_id,))
        db.execute(
            "UPDATE print_submission_parts SET lifecycle_status = 'queued' WHERE id = ?", (part_id,)
        )
        db.commit()

    uploaded: list[bytes] = []

    class FakeAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            uploaded.append(gcode)
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: FakeAdapter(),
    )

    res = dispatch_worker.dispatch_next_for_printer(dispatch_db, "one")
    assert res is not None
    assert res["batch_id"] == batch_id
    assert res["started"] is True
    assert uploaded == [b"; READY GCODE"]
    with open_db(dispatch_db) as db:
        b = db.execute(
            "SELECT state, printer_id FROM dispatch_batches WHERE id = ?", (batch_id,)
        ).fetchone()
        assert b == ("printing", "one")
        p = db.execute(
            "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?", (part_id,)
        ).fetchone()
        assert p == ("printing",)


def test_dispatch_worker_zero_slice_downtime_optimization_and_schedule_all(
    dispatch_db, monkeypatch, tmp_path
) -> None:
    from pathlib import Path

    from fixture_slicer import fixture_slice_stl

    from backend.batching.gcode import parse_gcode

    stl_path = Path(__file__).resolve().parent / "stl" / "cube_20mm.stl"
    gcode_bytes = fixture_slice_stl(stl_path, tmp_path / "out").read_bytes()
    parsed = parse_gcode(gcode_bytes.decode("utf-8"))

    # Older submission in PETG white (1 copy)
    _petg_sub, petg_part = _insert_submission_with_slice(
        dispatch_db, title="Older PETG", approval_status="approved"
    )
    # Newer submission in PLA black (2 copies) matching printer's loaded filament
    pla_sub, pla_part = _insert_submission_with_slice(
        dispatch_db, title="Loaded PLA x2", approval_status="approved"
    )

    with open_db(dispatch_db) as db:
        db.execute(
            "UPDATE printers SET loaded_material = 'PLA', loaded_color = 'black' WHERE id = 'one'"
        )
        db.execute(
            "UPDATE print_submission_parts SET material = 'PETG', color = 'white' WHERE id = ?",
            (petg_part,),
        )
        db.execute("UPDATE print_submission_parts SET copies = 2 WHERE id = ?", (pla_part,))
        for pid in (petg_part, pla_part):
            db.execute(
                """UPDATE part_slices
                   SET gcode = ?, gcode_sha256 = ?, duration_s = ?, filament_mm = ?,
                       footprint_min_x = ?, footprint_min_y = ?, footprint_max_x = ?, footprint_max_y = ?,
                       layer_count = ?
                   WHERE part_id = ?""",
                (
                    gcode_bytes,
                    sha256(gcode_bytes).hexdigest(),
                    float(parsed.duration_s or 120.0),
                    float(parsed.filament_mm or 500.0),
                    *parsed.footprint,
                    len(parsed.layers),
                    pid,
                ),
            )
        db.commit()

    class FakeAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: FakeAdapter(),
    )

    dispatched = dispatch_worker.schedule_and_dispatch_printers(dispatch_db)
    assert len(dispatched) == 1
    assert dispatched[0]["submission_id"] == pla_sub
    assert dispatched[0]["item_count"] == 2


def test_dispatch_worker_shift_fit_gate_fr10(dispatch_db, monkeypatch) -> None:
    from datetime import UTC, datetime, timedelta

    _sub_id, part_id = _insert_submission_with_slice(
        dispatch_db, title="Long Print", approval_status="approved"
    )
    # duration_s is 1200s (20 minutes)

    class FakeAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: FakeAdapter(),
    )

    now = datetime.now(UTC)

    # 1) Outside shift (future shift only) -> skipped
    with open_db(dispatch_db) as db:
        db.execute(
            """INSERT INTO staff_shifts (id, starts_at, ends_at, created_at)
               VALUES ('s1', ?, ?, ?)""",
            (
                (now + timedelta(hours=2)).isoformat(),
                (now + timedelta(hours=5)).isoformat(),
                now.isoformat(),
            ),
        )
    assert dispatch_worker.dispatch_next_for_printer(dispatch_db, "one") is None

    # 2) Active shift with only 10 minutes remaining (< 20m print) -> skipped
    with open_db(dispatch_db) as db:
        db.execute("DELETE FROM staff_shifts")
        db.execute(
            """INSERT INTO staff_shifts (id, starts_at, ends_at, created_at)
               VALUES ('s2', ?, ?, ?)""",
            (
                (now - timedelta(minutes=10)).isoformat(),
                (now + timedelta(minutes=10)).isoformat(),
                now.isoformat(),
            ),
        )
    assert dispatch_worker.dispatch_next_for_printer(dispatch_db, "one") is None

    # Also test ready_batch path against the same tight shift
    ready_id = str(uuid4())
    with open_db(dispatch_db) as db:
        slice_id = db.execute("SELECT id FROM part_slices WHERE part_id = ?", (part_id,)).fetchone()[0]
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color, profile,
                    state, initial_priority, duration_s, merged_gcode, merged_gcode_sha256,
                    submitted_at, created_at, updated_at)
               VALUES (?, NULL, 'prusa-core-one+', 'Ready Long', 'PLA', 'black', 'standard',
                       'ready', 5, 1200.0, ?, ?, ?, ?, ?)""",
            (ready_id, b"; READY", sha256(b"; READY").hexdigest(), _utc_iso(), _utc_iso(), _utc_iso()),
        )
        db.execute(
            "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index, part_slice_id) VALUES (?, ?, 0, ?)",
            (ready_id, part_id, slice_id),
        )
    assert dispatch_worker.dispatch_next_for_printer(dispatch_db, "one") is None

    # 3) Extend shift to 2 hours remaining -> ready_batch now fits and dispatches!
    with open_db(dispatch_db) as db:
        db.execute(
            "UPDATE staff_shifts SET ends_at = ? WHERE id = 's2'",
            ((now + timedelta(hours=2)).isoformat(),),
        )
    res = dispatch_worker.dispatch_next_for_printer(dispatch_db, "one")
    assert res is not None
    assert res["batch_id"] == ready_id


def test_dispatch_preserves_initial_priority_and_two_phase_rollback_allows_retry(
    dispatch_db, monkeypatch
) -> None:
    sub_id, part_id = _insert_submission_with_slice(
        dispatch_db, title="High Prio", approval_status="approved"
    )
    with open_db(dispatch_db) as db:
        db.execute("UPDATE print_submissions SET priority = 7.5 WHERE id = ?", (sub_id,))

    seen_during_upload: list[tuple[str, str | None, str | None]] = []

    class FailingAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            with open_db(dispatch_db) as db:
                p = db.execute(
                    "SELECT status, active_batch_id FROM printers WHERE id = 'one'"
                ).fetchone()
                b = db.execute(
                    "SELECT state FROM dispatch_batches WHERE id = ?", (p[1],)
                ).fetchone()
                seen_during_upload.append((p[0], p[1], b[0] if b else None))
            raise RuntimeError("upload boom")

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: FailingAdapter(),
    )

    with pytest.raises(RuntimeError, match="upload boom"):
        dispatch_worker.dispatch_next_for_printer(dispatch_db, "one")

    # During upload, printer & batch must both exist in dispatch_pending (no phantom active_batch_id)
    assert len(seen_during_upload) == 1
    assert seen_during_upload[0][0] == "dispatch_pending"
    assert seen_during_upload[0][1] is not None
    assert seen_during_upload[0][2] == "dispatch_pending"

    failed_batch_id = seen_during_upload[0][1]
    with open_db(dispatch_db) as db:
        b_state = db.execute(
            "SELECT state FROM dispatch_batches WHERE id = ?", (failed_batch_id,)
        ).fetchone()[0]
        p_row = db.execute(
            "SELECT status, active_batch_id FROM printers WHERE id = 'one'"
        ).fetchone()
        part_status = db.execute(
            "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?", (part_id,)
        ).fetchone()[0]
    assert b_state == "failed"
    assert p_row == ("available", None)
    assert part_status == "submitted"

    # Retry succeeds and preserves initial_priority = 7.5
    class OkAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: OkAdapter(),
    )
    res = dispatch_worker.dispatch_next_for_printer(dispatch_db, "one")
    assert res is not None
    with open_db(dispatch_db) as db:
        b_row = db.execute(
            "SELECT state, initial_priority FROM dispatch_batches WHERE id = ?",
            (res["batch_id"],),
        ).fetchone()
    assert b_row == ("printing", 7.5)


def test_dispatch_concurrent_multicopy_and_awaiting_clearance_preservation(
    dispatch_db, monkeypatch
) -> None:
    import time
    from concurrent.futures import ThreadPoolExecutor

    now = _utc_iso()
    with open_db(dispatch_db) as db:
        db.execute(
            """INSERT INTO printers
                   (id, name, model_key, manufacturer, bed_x_mm, bed_y_mm, bed_z_mm, status, updated_at)
               VALUES ('two', 'Prusa Core ONE (two)', 'prusa-core-one+', 'Prusa Research',
                       250, 220, 270, 'available', ?)""",
            (now,),
        )
        db.execute(
            """INSERT INTO printer_connections
                   (printer_id, provider, transport, config, credentials, enabled, updated_at)
               VALUES ('two', 'prusa_link', 'direct', '{"base_url":"http://127.0.0.2"}',
                       '{"api_key":"k"}', 1, ?)""",
            (now,),
        )

    _sub_id, part_id = _insert_submission_with_slice(
        dispatch_db, title="Concurrent Multi", approval_status="approved"
    )
    with open_db(dispatch_db) as db:
        db.execute("UPDATE print_submission_parts SET copies = 2 WHERE id = ?", (part_id,))

    class SlowAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            time.sleep(0.03)
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: SlowAdapter(),
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(dispatch_worker.dispatch_next_for_printer, dispatch_db, "one")
        f2 = pool.submit(dispatch_worker.dispatch_next_for_printer, dispatch_db, "two")
        r1, r2 = f1.result(), f2.result()

    # Only one copy_index=0 and one copy_index=1 should ever be active (no double dispatch!)
    dispatched = [r for r in (r1, r2) if r is not None]
    assert len(dispatched) >= 1
    with open_db(dispatch_db) as db:
        active_copies = db.execute(
            """SELECT dbi.copy_index
               FROM dispatch_batch_items dbi
               JOIN dispatch_batches b ON b.id = dbi.batch_id
               WHERE dbi.part_id = ?
                 AND b.state IN ('ready', 'dispatch_pending', 'printing', 'awaiting_clearance')""",
            (part_id,),
        ).fetchall()
    copy_indices = [row[0] for row in active_copies]
    assert len(copy_indices) == len(set(copy_indices))

    # Also verify Phase 2 never overwrites awaiting_clearance on a multi-copy part
    _sub2, part2 = _insert_submission_with_slice(
        dispatch_db, title="Awaiting Clearance Guard", approval_status="approved"
    )
    with open_db(dispatch_db) as db:
        db.execute("UPDATE printers SET status = 'available', active_batch_id = NULL WHERE id = 'one'")
        db.execute(
            "UPDATE print_submission_parts SET copies = 2, lifecycle_status = 'printing' WHERE id = ?",
            (part2,),
        )

    class MutatingAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            # Simulate copy 0 finishing on another printer while copy 1 is uploading
            with open_db(dispatch_db) as db:
                db.execute(
                    "UPDATE print_submission_parts SET lifecycle_status = 'awaiting_clearance' WHERE id = ?",
                    (part2,),
                )
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: MutatingAdapter(),
    )
    res_guard = dispatch_worker.dispatch_next_for_printer(dispatch_db, "one")
    assert res_guard is not None
    with open_db(dispatch_db) as db:
        status_after = db.execute(
            "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?",
            (part2,),
        ).fetchone()[0]
    assert status_after == "awaiting_clearance"


def test_dispatch_skips_oversized_anchor_and_dispatches_next_part(
    dispatch_db, monkeypatch
) -> None:
    oversized_sub, oversized_part = _insert_submission_with_slice(
        dispatch_db, title="Oversized", approval_status="approved"
    )
    ok_sub, ok_part = _insert_submission_with_slice(
        dispatch_db, title="Fits Bed", approval_status="approved"
    )
    oversized_gcode = b"M83\n;LAYER_CHANGE\n;Z:0.2\nG1 X0 Y0 F1200\nG1 X300 Y300 E0.5\nM84\n"
    ok_gcode = b"M83\n;LAYER_CHANGE\n;Z:0.2\nG1 X10 Y10 F1200\nG1 X30 Y30 E0.5\nM84\n"
    with open_db(dispatch_db) as db:
        db.execute("UPDATE print_submissions SET priority = 10 WHERE id = ?", (oversized_sub,))
        db.execute("UPDATE print_submissions SET priority = 1 WHERE id = ?", (ok_sub,))
        db.execute(
            "UPDATE part_slices SET gcode = ?, gcode_sha256 = ? WHERE part_id = ?",
            (oversized_gcode, sha256(oversized_gcode).hexdigest(), oversized_part),
        )
        db.execute(
            "UPDATE part_slices SET gcode = ?, gcode_sha256 = ? WHERE part_id = ?",
            (ok_gcode, sha256(ok_gcode).hexdigest(), ok_part),
        )

    class OkAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: OkAdapter(),
    )
    res = dispatch_worker.dispatch_next_for_printer(dispatch_db, "one")
    assert res is not None
    assert res["submission_id"] == ok_sub


def test_dispatch_worker_phase2_guard_skips_updates_when_batch_not_pending(
    dispatch_db, monkeypatch
) -> None:
    sub_id, part_id = _insert_submission_with_slice(
        dispatch_db, title="Raced New Batch", approval_status="approved"
    )

    class CancelingAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            with open_db(dispatch_db) as db:
                db.execute(
                    "UPDATE dispatch_batches SET state = 'canceled' WHERE state = 'dispatch_pending'"
                )
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: CancelingAdapter(),
    )
    assert dispatch_worker.dispatch_next_for_printer(dispatch_db, "one") is None
    with open_db(dispatch_db) as db:
        assert db.execute(
            "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?", (part_id,)
        ).fetchone() == ("queued",)
        assert db.execute(
            "SELECT COUNT(*) FROM audit_events WHERE entity_id = ? AND event_type = 'submission_dispatched'",
            (sub_id,),
        ).fetchone() == (0,)
        assert db.execute(
            "SELECT COUNT(*) FROM notification_outbox WHERE part_id = ? AND event_type = 'printing'",
            (part_id,),
        ).fetchone() == (0,)

    # Ready-batch path guard as well.
    ready_id = str(uuid4())
    now = _utc_iso()
    with open_db(dispatch_db) as db:
        slice_id = db.execute(
            "SELECT id FROM part_slices WHERE part_id = ?", (part_id,)
        ).fetchone()[0]
        db.execute(
            "UPDATE printers SET status = 'available', active_batch_id = NULL WHERE id = 'one'"
        )
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color, profile,
                    state, initial_priority, duration_s, merged_gcode, merged_gcode_sha256,
                    submitted_at, created_at, updated_at)
               VALUES (?, NULL, 'prusa-core-one+', 'Raced Ready', 'PLA', 'black', 'standard',
                       'ready', 5, 1200.0, ?, ?, ?, ?, ?)""",
            (ready_id, b"; READY", sha256(b"; READY").hexdigest(), now, now, now),
        )
        db.execute(
            "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index, part_slice_id) VALUES (?, ?, 0, ?)",
            (ready_id, part_id, slice_id),
        )

    assert dispatch_worker.dispatch_next_for_printer(dispatch_db, "one") is None
    with open_db(dispatch_db) as db:
        assert db.execute(
            "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?", (part_id,)
        ).fetchone() == ("queued",)
        assert db.execute(
            "SELECT COUNT(*) FROM notification_outbox WHERE part_id = ? AND event_type = 'printing'",
            (part_id,),
        ).fetchone() == (0,)


def test_dispatch_worker_blocks_auto_dispatch_after_canceled_print_until_cleared(
    dispatch_db, monkeypatch
) -> None:
    _sub_id, _part_id = _insert_submission_with_slice(
        dispatch_db, title="Next Job", approval_status="approved"
    )
    now = _utc_iso()
    with open_db(dispatch_db) as db:
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color, profile,
                    state, submitted_at, finished_at, created_at, updated_at)
               VALUES ('canceled-job', 'one', 'prusa-core-one+', 'Canceled', 'PLA', 'black',
                       'standard', 'canceled', ?, ?, ?, ?)""",
            (now, now, now, now),
        )
        db.execute(
            "UPDATE printers SET status = 'available', bed_clear = 0, active_batch_id = NULL WHERE id = 'one'"
        )

    class OkAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: OkAdapter(),
    )
    # Blocked while bed_clear = 0 after a canceled print.
    assert dispatch_worker.dispatch_next_for_printer(dispatch_db, "one") is None

    # Allowed once bed_clear = 1.
    with open_db(dispatch_db) as db:
        db.execute("UPDATE printers SET bed_clear = 1, bed_cleared_at = ? WHERE id = 'one'", (now,))
    res = dispatch_worker.dispatch_next_for_printer(dispatch_db, "one")
    assert res is not None


def test_dispatch_worker_trimmed_oversized_anchor_removes_trimmed_item(
    dispatch_db, monkeypatch
) -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    sub_skip, part_skip = _insert_submission_with_slice(
        dispatch_db, title="Zero Dur Skipped", approval_status="approved"
    )
    sub_bad, part_bad = _insert_submission_with_slice(
        dispatch_db, title="Oversized Trimmed Anchor", approval_status="approved"
    )
    sub_ok, part_ok = _insert_submission_with_slice(
        dispatch_db, title="Valid Fit", approval_status="approved"
    )
    with open_db(dispatch_db) as db:
        # Active shift with 30m remaining
        db.execute(
            """INSERT INTO staff_shifts (id, starts_at, ends_at, created_at)
               VALUES ('s-trim', ?, ?, ?)""",
            (
                (now - timedelta(minutes=5)).isoformat(),
                (now + timedelta(minutes=30)).isoformat(),
                now.isoformat(),
            ),
        )
        db.execute("UPDATE print_submissions SET priority = 30 WHERE id = ?", (sub_skip,))
        db.execute("UPDATE print_submissions SET priority = 20 WHERE id = ?", (sub_bad,))
        db.execute("UPDATE print_submissions SET priority = 10 WHERE id = ?", (sub_ok,))
        # Give all positive durations and mergeable minimal G-code so pack_single_plate
        # returns >1 item and triggers _trim_bucket_to_shift.
        small_gcode = b"M83\n;LAYER_CHANGE\n;Z:0.2\nG1 X10 Y10 F1200\nG1 X20 Y20 E0.5\nM84\n"
        small_sha = sha256(small_gcode).hexdigest()
        db.execute(
            "UPDATE part_slices SET duration_s = 120.0, gcode = ?, gcode_sha256 = ? WHERE part_id IN (?, ?, ?)",
            (small_gcode, small_sha, part_skip, part_bad, part_ok),
        )

    orig_pack = dispatch_worker.pack_single_plate
    call_count = 0

    def fake_trim(bucket, _rem_s):
        # Skip bucket[0] (part_skip) so trimmed[0] is part_bad, NOT remaining_bucket[0].
        return [item for item in bucket if item.part_id != part_skip]

    def fake_pack(items, model_key, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # First call on full bucket returns >1 item with duration > remaining_shift_s to trigger trim.
            res = orig_pack(items, model_key, **kwargs)
            return dispatch_worker.PackedPlateResult(
                items=res.items,
                gcode_bytes=res.gcode_bytes,
                duration_s=99999.0,
                filament_mm=res.filament_mm,
                merged=res.merged,
            )
        if items and items[0].part_id == part_bad:
            raise ValueError("trimmed anchor too large")
        return orig_pack(items, model_key, **kwargs)

    monkeypatch.setattr(dispatch_worker, "_trim_bucket_to_shift", fake_trim)
    monkeypatch.setattr(dispatch_worker, "pack_single_plate", fake_pack)

    class OkAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: OkAdapter(),
    )
    res = dispatch_worker.dispatch_next_for_printer(dispatch_db, "one")
    assert res is not None
    with open_db(dispatch_db) as db:
        dispatched_parts = {
            r[0]
            for r in db.execute(
                "SELECT part_id FROM dispatch_batch_items WHERE batch_id = ?",
                (res["batch_id"],),
            ).fetchall()
        }
    assert part_bad not in dispatched_parts
    assert part_skip in dispatched_parts
    assert part_ok in dispatched_parts
