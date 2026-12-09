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
