"""Tests for operator print queue approval endpoints and lifecycle integration."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.db import apply_drizzle_migrations, open_db
from backend.operator_api import _utc_iso, hash_password, seed_operator_defaults
from backend.priority_scheduling import PriorityPolicy, StaffShift
from backend.slice_worker import eligibility
from backend.submissions import create_app


@pytest.fixture
def approval_env(tmp_path, monkeypatch, seed_test_printers):
    db_path = tmp_path / "approval_test.db"
    url = f"file:{db_path}"
    apply_drizzle_migrations(url)
    monkeypatch.setenv("TURSO_DATABASE_URL", url)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("FRONTEND_ORIGINS", "http://testserver")

    op_member_id = str(uuid4())
    now_iso = _utc_iso()
    with open_db(url) as db:
        seed_operator_defaults(db)
        seed_test_printers(db)
        db.execute(
            "INSERT INTO members (id, created_at, updated_at) VALUES (?, ?, ?)",
            (op_member_id, now_iso, now_iso),
        )
        db.execute(
            """INSERT INTO member_identities
                   (provider, subject, member_id, display_name,
                    password_hash, role, organizer, active)
               VALUES ('hive', 'op.tester', ?, 'Op Tester', ?, 'operator', 1, 1)""",
            (op_member_id, hash_password("operator-secret-pw")),
        )
    return url


def _login_operator(client: TestClient) -> str:
    resp = client.post(
        "/api/auth/operator/login",
        json={"username": "op.tester", "password": "operator-secret-pw"},
    )
    assert resp.status_code == 200, resp.text
    csrf = resp.cookies.get("printhive_csrf")
    assert csrf
    return csrf


def _seed_submission(
    db_url: str,
    *,
    title: str = "Gearbox Housing",
    email: str = "student@purdue.edu",
    with_completed_slice: bool = False,
) -> tuple[str, str]:
    sub_id = str(uuid4())
    part_id = str(uuid4())
    now_iso = _utc_iso()
    stl_bytes = b"solid cube\nendsolid cube\n"
    with open_db(db_url) as db:
        db.execute(
            """INSERT INTO print_submissions
                   (id, title, email, notes, request_hash, status, priority, created_at, updated_at)
               VALUES (?, ?, ?, 'Please check overhangs', ?, 'submitted', 0, ?, ?)""",
            (sub_id, title, email, sha256(sub_id.encode()).hexdigest(), now_iso, now_iso),
        )
        db.execute(
            """INSERT INTO print_submission_parts
                   (id, submission_id, position, filename, file_size_bytes, file_sha256, model,
                    profile, material, color, supports, units, scale_percent, copies, mirror,
                    rotation, bbox_x_mm, bbox_y_mm, bbox_z_mm, lifecycle_status, created_at)
               VALUES (?, ?, 1, 'gearbox.stl', ?, ?, ?, 'standard', 'PLA', 'black', 'operator',
                       'mm', 100.0, 1, 0, '[1,0,0,0,1,0,0,0,1]', 40.0, 40.0, 20.0,
                       'submitted', ?)""",
            (
                part_id,
                sub_id,
                len(stl_bytes),
                sha256(stl_bytes).hexdigest(),
                stl_bytes,
                now_iso,
            ),
        )
        if with_completed_slice:
            db.execute(
                """INSERT INTO part_slices
                       (id, part_id, printer_model_key, status, gcode, duration_s, filament_mm,
                        created_at, updated_at)
                   VALUES (?, ?, 'prusa-core-one+', 'completed', ?, 1800.0, 4200.0, ?, ?)""",
                (str(uuid4()), part_id, b"; GCODE", now_iso, now_iso),
            )
    return sub_id, part_id


def test_approvals_require_auth(approval_env):
    with TestClient(create_app()) as client:
        resp = client.get("/api/operator/approvals")
        assert resp.status_code == 401


def test_list_detail_and_model_streaming(approval_env):
    sub_id, part_id = _seed_submission(approval_env, with_completed_slice=True)

    with TestClient(create_app()) as client:
        _login_operator(client)

        dash = client.get("/api/operator/dashboard")
        assert dash.status_code == 200
        dash_data = dash.json()
        assert dash_data["pending_approval_count"] == 1
        assert dash_data["pending_approvals"][0]["id"] == sub_id

        listed = client.get("/api/operator/approvals?status=pending")
        assert listed.status_code == 200
        payload = listed.json()
        assert payload["counts"]["pending"] == 1
        assert len(payload["submissions"]) == 1
        assert payload["submissions"][0]["parts"][0]["id"] == part_id
        assert payload["submissions"][0]["parts"][0]["slice_summary"]["filament_mm"] == 4200.0

        detail = client.get(f"/api/operator/approvals/{sub_id}")
        assert detail.status_code == 200
        assert detail.json()["submission"]["id"] == sub_id

        model_resp = client.get(f"/api/operator/approvals/{sub_id}/parts/{part_id}/model")
        assert model_resp.status_code == 200
        assert model_resp.content.startswith(b"solid cube")


def test_approve_with_modifications_invalidates_slices_and_records_audit(approval_env):
    sub_id, part_id = _seed_submission(approval_env, with_completed_slice=True)

    with TestClient(create_app()) as client:
        csrf = _login_operator(client)
        rotated = [0.0, -1.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0]
        resp = client.post(
            f"/api/operator/approvals/{sub_id}/approve",
            headers={"X-CSRF-Token": csrf, "Origin": "http://testserver"},
            json={
                "operator_note": "Rotated 90 deg and switched to PETG tree supports.",
                "parts": [
                    {
                        "part_id": part_id,
                        "rotation": rotated,
                        "material": "PETG",
                        "color": "white",
                        "supports": "tree",
                        "copies": 2,
                    }
                ],
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["modified_parts"] == [part_id]
        assert data["invalidated_slices"] == 1
        sub = data["submission"]
        assert sub["approval_status"] == "approved"
        assert sub["reviewed_by"] == "Op Tester"
        assert sub["operator_note"] == "Rotated 90 deg and switched to PETG tree supports."
        part = sub["parts"][0]
        assert part["rotation"] == rotated
        assert part["material"] == "PETG"
        assert part["color"] == "white"
        assert part["supports"] == "tree"
        assert part["copies"] == 2
        assert part["slice_summary"] is None

        # Second approval should return 409 conflict.
        dup = client.post(
            f"/api/operator/approvals/{sub_id}/approve",
            headers={"X-CSRF-Token": csrf, "Origin": "http://testserver"},
            json={"parts": []},
        )
        assert dup.status_code == 409

    with open_db(approval_env) as db:
        slices_left = db.execute(
            "SELECT count(*) FROM part_slices WHERE part_id = ?", (part_id,)
        ).fetchone()[0]
        assert slices_left == 0
        audit = db.execute(
            "SELECT event_type, details FROM audit_events WHERE entity_id = ?",
            (sub_id,),
        ).fetchone()
        assert audit is not None
        assert audit[0] == "submission_approved"
        assert json.loads(audit[1])["invalidated_slices"] == 1
        outbox = db.execute(
            "SELECT event_type, payload FROM notification_outbox WHERE part_id = ?",
            (part_id,),
        ).fetchone()
        assert outbox is not None
        assert outbox[0] == "submission_approved"
        assert json.loads(outbox[1])["recipient"] == "student@purdue.edu"


def test_reject_requires_message_blocks_eligibility_and_surfaces_in_my_prints(
    approval_env, member_sign_in
):
    sub_id, _part_id = _seed_submission(approval_env, with_completed_slice=True)

    with TestClient(create_app()) as client:
        csrf = _login_operator(client)

        blank = client.post(
            f"/api/operator/approvals/{sub_id}/reject",
            headers={"X-CSRF-Token": csrf, "Origin": "http://testserver"},
            json={"message": "   "},
        )
        assert blank.status_code == 422

        reject_resp = client.post(
            f"/api/operator/approvals/{sub_id}/reject",
            headers={"X-CSRF-Token": csrf, "Origin": "http://testserver"},
            json={"message": "Wall thickness under 0.8mm will not survive printing."},
        )
        assert reject_resp.status_code == 200, reject_resp.text
        sub = reject_resp.json()["submission"]
        assert sub["approval_status"] == "rejected"
        assert sub["status"] == "canceled"
        assert sub["rejection_message"] == "Wall thickness under 0.8mm will not survive printing."

    with TestClient(create_app()) as client:
        member_sign_in(approval_env, client)
        my_prints = client.get(f"/api/my-prints?ids={sub_id}")
        assert my_prints.status_code == 200
        prints = my_prints.json()["prints"]
        assert len(prints) == 1
        assert prints[0]["status"] == "canceled"
        assert prints[0]["approval_status"] == "rejected"
        assert (
            prints[0]["rejection_message"]
            == "Wall thickness under 0.8mm will not survive printing."
        )

    now = datetime.now(UTC)
    eligible = eligibility(
        approval_env,
        "prusa-core-one+",
        [StaffShift(start=now, end=now + timedelta(hours=4))],
        now=now,
        policy=PriorityPolicy(1.0),
    )
    assert all(str(row.submission_id) != sub_id for row in eligible)


def test_dispatch_approved_submission_uploads_gcode_and_creates_batch(approval_env, monkeypatch):
    from backend import printer_gateway
    from backend.printers.base import UploadResult

    sub_id, part_id = _seed_submission(approval_env, with_completed_slice=True)

    uploaded_calls: list[tuple[str, bytes, bool]] = []

    class FakeAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            uploaded_calls.append((filename, gcode, start_print))
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _db_url, auth_token=None: FakeAdapter(),
    )
    monkeypatch.setattr(
        printer_gateway,
        "refresh_printer",
        lambda _pid, _db_url, auth_token=None: None,
    )

    with TestClient(create_app()) as client:
        csrf = _login_operator(client)
        app_resp = client.post(
            f"/api/operator/approvals/{sub_id}/approve",
            headers={"X-CSRF-Token": csrf, "Origin": "http://testserver"},
            json={"parts": []},
        )
        assert app_resp.status_code == 200

        disp_resp = client.post(
            f"/api/operator/approvals/{sub_id}/dispatch",
            headers={"X-CSRF-Token": csrf, "Origin": "http://testserver"},
            json={"printer_id": "prusa-core-one+", "start_print": True},
        )
        assert disp_resp.status_code == 200, disp_resp.text
        data = disp_resp.json()
        assert data["printer_id"] == "prusa-core-one+"
        assert data["started"] is True
        assert data["remote_path"].startswith("/usb/gearbox_")
        assert len(uploaded_calls) == 1
        assert uploaded_calls[0][1] == b"; GCODE"
        assert uploaded_calls[0][2] is True

    with open_db(approval_env) as db:
        sub_status = db.execute(
            "SELECT status FROM print_submissions WHERE id = ?", (sub_id,)
        ).fetchone()[0]
        assert sub_status == "printing"
        part_status = db.execute(
            "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?", (part_id,)
        ).fetchone()[0]
        assert part_status == "printing"


def test_dispatch_rejects_pending_and_does_not_open_adapter_on_slice_failure(
    approval_env, monkeypatch
):
    from backend import printer_gateway, slice_worker

    sub_id, _ = _seed_submission(approval_env)

    def unexpected_adapter(*args, **kwargs):
        pytest.fail("Opened a printer adapter before dispatch prerequisites passed")

    def fail_slice(*args, **kwargs):
        raise slice_worker.UnsupportedJob("unsupported test model")

    monkeypatch.setattr(printer_gateway, "get_adapter_for_printer", unexpected_adapter)
    monkeypatch.setattr(slice_worker, "slice_part_for_printer", fail_slice)
    with TestClient(create_app()) as client:
        headers = {"X-CSRF-Token": _login_operator(client), "Origin": "http://testserver"}
        url = f"/api/operator/approvals/{sub_id}/dispatch"
        body = {"printer_id": "prusa-core-one+", "start_print": True}
        assert client.post(url, json=body, headers=headers).status_code == 409
        with open_db(approval_env) as db:
            db.execute("UPDATE print_submissions SET approval_status = 'approved' WHERE id = ?", (sub_id,))
        response = client.post(url, json=body, headers=headers)
        assert response.status_code == 400
        assert response.json()["detail"] == "unsupported test model"
        with open_db(approval_env) as db:
            db.execute("UPDATE printers SET status = 'maintenance', held = 1 WHERE id = 'prusa-core-one+'")
        assert client.post(url, json=body, headers=headers).status_code == 409


def test_transformed_slice_failure_releases_claim_without_retry(approval_env, monkeypatch):
    from backend import slice_worker

    sub_id, part_id = _seed_submission(approval_env)
    calls = []

    def fail_slice(db, received_part_id, printer, **kwargs):
        calls.append(received_part_id)
        raise slice_worker.UnsupportedJob("unsupported transform")

    monkeypatch.setattr(slice_worker, "slice_part_for_printer", fail_slice)
    result = slice_worker.process_one(approval_env, "prusa-core-one+", apply_transforms=True)
    assert str(result) == sub_id
    assert calls == [part_id]
    with open_db(approval_env) as db:
        assert db.execute(
            "SELECT status, claim_token, lease_until FROM part_slices WHERE part_id = ?",
            (part_id,),
        ).fetchone() == ("failed", None, None)


def test_slice_part_for_printer_applies_supports_none_without_angle(approval_env):
    import json
    from pathlib import Path

    from backend import slice_worker

    _sub_id, part_id = _seed_submission(approval_env)
    valid_stl = (
        b"solid tri\n"
        b"  facet normal 0 0 1\n"
        b"    outer loop\n"
        b"      vertex 0 0 0\n"
        b"      vertex 10 0 0\n"
        b"      vertex 0 10 10\n"
        b"    endloop\n"
        b"  endfacet\n"
        b"endsolid tri\n"
    )
    with open_db(approval_env) as db:
        db.execute(
            "UPDATE print_submission_parts SET model = ?, supports = 'none', support_angle = NULL WHERE id = ?",
            (valid_stl, part_id),
        )
        db.commit()

    captured_proc: dict[str, object] = {}

    def fake_slicer(stl_path, output_dir, *, settings, datadir, material, profile, printer, working_dir):
        _machine, proc_path = settings.split(";", 1)
        captured_proc.update(json.loads(Path(proc_path).read_text(encoding="utf-8")))
        out = Path(output_dir) / "out.gcode"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            "; estimated printing time (normal mode) = 1m 0s\n"
            "; filament used [mm] = 100.0\n"
            "; total layer number: 1\n"
            ";LAYER_CHANGE\n"
            ";Z:0.2\n"
            "G1 X10 Y10 E1.0\n"
            "G1 X20 Y20 E2.0\n",
            encoding="utf-8",
        )
        return out

    with open_db(approval_env) as db:
        slice_worker.slice_part_for_printer(
            db, part_id, "prusa-core-one+", slicer=fake_slicer
        )

    assert captured_proc.get("enable_support") == "0"


def test_dispatch_rejects_multipart_and_persists_gcode_on_ready_batch(approval_env, monkeypatch):
    from hashlib import sha256
    from uuid import uuid4

    from backend import printer_gateway
    from backend.printers.base import PrinterUnavailableError, UploadResult

    sub_id, part1_id = _seed_submission(approval_env, with_completed_slice=True)

    # 1) Multi-part submission is rejected with 400.
    with open_db(approval_env) as db:
        db.execute(
            "UPDATE print_submissions SET approval_status = 'approved' WHERE id = ?",
            (sub_id,),
        )
        part2_id = str(uuid4())
        row = db.execute(
            "SELECT model, file_size_bytes, file_sha256, created_at FROM print_submission_parts WHERE id = ?",
            (part1_id,),
        ).fetchone()
        db.execute(
            """INSERT INTO print_submission_parts
                   (id, submission_id, position, filename, file_size_bytes, file_sha256, model,
                    profile, material, color, supports, units, scale_percent, copies, mirror,
                    rotation, lifecycle_status, created_at)
               VALUES (?, ?, 2, 'gearbox2.stl', ?, ?, ?, 'standard', 'PLA', 'black', 'operator',
                       'mm', 100, 1, 0, '[1,0,0,0,1,0,0,0,1]', 'submitted', ?)""",
            (part2_id, sub_id, row[1], row[2], row[0], row[3]),
        )
        db.commit()

    with TestClient(create_app()) as client:
        headers = {"X-CSRF-Token": _login_operator(client), "Origin": "http://testserver"}
        multi_resp = client.post(
            f"/api/operator/approvals/{sub_id}/dispatch",
            headers=headers,
            json={"printer_id": "prusa-core-one+", "start_print": True},
        )
        assert multi_resp.status_code == 400
        assert "single-part" in multi_resp.json()["detail"].lower()

        # Remove second part and test upload failure releases printer claim.
        with open_db(approval_env) as db:
            db.execute("DELETE FROM print_submission_parts WHERE id = ?", (part2_id,))
            db.commit()

        class FailingAdapter:
            def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
                # While upload is running, the printer must already be claimed.
                with open_db(approval_env) as check_db:
                    status, active_batch = check_db.execute(
                        "SELECT status, active_batch_id FROM printers WHERE id = 'prusa-core-one+'"
                    ).fetchone()
                    assert status == "dispatch_pending"
                    assert active_batch is not None
                raise PrinterUnavailableError("printer offline")

            def close(self):
                pass

        monkeypatch.setattr(
            printer_gateway,
            "get_adapter_for_printer",
            lambda _pid, _url, auth_token=None: FailingAdapter(),
        )
        fail_resp = client.post(
            f"/api/operator/approvals/{sub_id}/dispatch",
            headers=headers,
            json={"printer_id": "prusa-core-one+", "start_print": True},
        )
        assert fail_resp.status_code == 502
        with open_db(approval_env) as db:
            assert db.execute(
                "SELECT status, active_batch_id FROM printers WHERE id = 'prusa-core-one+'"
            ).fetchone() == ("available", None)

        # Now test start_print=False persists merged_gcode on the ready batch.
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
        monkeypatch.setattr(
            printer_gateway,
            "refresh_printer",
            lambda _pid, _url, auth_token=None: None,
        )
        ready_resp = client.post(
            f"/api/operator/approvals/{sub_id}/dispatch",
            headers=headers,
            json={"printer_id": "prusa-core-one+", "start_print": False},
        )
        assert ready_resp.status_code == 200, ready_resp.text
        batch_id = ready_resp.json()["batch_id"]
        with open_db(approval_env) as db:
            state, merged_gcode, digest = db.execute(
                "SELECT state, merged_gcode, merged_gcode_sha256 FROM dispatch_batches WHERE id = ?",
                (batch_id,),
            ).fetchone()
            assert state == "ready"
            assert bytes(merged_gcode) == b"; GCODE"
            assert digest == sha256(b"; GCODE").hexdigest()


def test_dispatch_rejects_already_dispatched_or_active_submission(approval_env, monkeypatch):
    """Duplicate dispatch guard: non-dispatchable status or existing active batch -> 409."""
    from backend import printer_gateway

    sub_id, part_id = _seed_submission(approval_env, with_completed_slice=True)

    class FakeAdapter:
        def upload_gcode(self, filename, gcode, *, start_print=False):
            from backend.printers.base import UploadResult

            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _db_url, auth_token=None: FakeAdapter(),
    )

    with TestClient(create_app()) as client:
        headers = {"X-CSRF-Token": _login_operator(client), "Origin": "http://testserver"}
        url = f"/api/operator/approvals/{sub_id}/dispatch"
        body = {"printer_id": "prusa-core-one+", "start_print": True}

        with open_db(approval_env) as db:
            db.execute(
                "UPDATE print_submissions SET approval_status = 'approved' WHERE id = ?",
                (sub_id,),
            )
        # Status already 'printing' -> 409 duplicate dispatch risk guard.
        with open_db(approval_env) as db:
            db.execute(
                "UPDATE print_submissions SET status = 'printing' WHERE id = ?",
                (sub_id,),
            )
        resp = client.post(url, json=body, headers=headers)
        assert resp.status_code == 409
        assert "cannot be dispatched" in resp.json()["detail"]

        # Existing active (non-failed) batch for the part -> 409.
        with open_db(approval_env) as db:
            db.execute(
                "UPDATE print_submissions SET status = 'submitted' WHERE id = ?",
                (sub_id,),
            )
            batch_id = str(uuid4())
            now_iso = _utc_iso()
            db.execute(
                """INSERT INTO dispatch_batches
                       (id, printer_id, printer_model_key, title, material, color, profile,
                        state, initial_priority, submitted_at, created_at, updated_at)
                   VALUES (?, 'prusa-core-one+', 'prusa-core-one+', 'Existing', 'PLA', 'black', 'standard',
                           'ready', 0, ?, ?, ?)""",
                (batch_id, now_iso, now_iso, now_iso),
            )
            db.execute(
                "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index) VALUES (?, ?, 0)",
                (batch_id, part_id),
            )
        resp = client.post(url, json=body, headers=headers)
        assert resp.status_code == 409
        assert "active dispatch batch" in resp.json()["detail"]


def test_dispatch_slice_failure_restores_submission_status(approval_env, monkeypatch):
    """A failed dispatch must release the atomic submission claim (status back to submitted)."""
    from backend import slice_worker

    sub_id, _part_id = _seed_submission(approval_env)
    with open_db(approval_env) as db:
        db.execute(
            "UPDATE print_submissions SET approval_status = 'approved' WHERE id = ?",
            (sub_id,),
        )

    def fail_slice(*args, **kwargs):
        raise slice_worker.UnsupportedJob("unsupported test model")

    monkeypatch.setattr(slice_worker, "slice_part_for_printer", fail_slice)
    with TestClient(create_app()) as client:
        headers = {"X-CSRF-Token": _login_operator(client), "Origin": "http://testserver"}
        resp = client.post(
            f"/api/operator/approvals/{sub_id}/dispatch",
            json={"printer_id": "prusa-core-one+", "start_print": True},
            headers=headers,
        )
        assert resp.status_code == 400

    with open_db(approval_env) as db:
        row = db.execute(
            "SELECT status, approval_status FROM print_submissions WHERE id = ?", (sub_id,)
        ).fetchone()
        assert row[0] == "submitted"
        assert row[1] == "approved"


def test_dispatch_claim_blocks_second_concurrent_dispatch(approval_env, monkeypatch):
    """Once a dispatch claims the submission (status queued), a second attempt gets 409."""
    from backend import printer_gateway
    from backend.printers.base import UploadResult

    sub_id, _part_id = _seed_submission(approval_env, with_completed_slice=True)

    class FakeAdapter:
        def upload_gcode(self, filename, gcode, *, start_print=False):
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _db_url, auth_token=None: FakeAdapter(),
    )

    with open_db(approval_env) as db:
        db.execute(
            "UPDATE print_submissions SET approval_status = 'approved' WHERE id = ?",
            (sub_id,),
        )
    with TestClient(create_app()) as client:
        headers = {"X-CSRF-Token": _login_operator(client), "Origin": "http://testserver"}
        url = f"/api/operator/approvals/{sub_id}/dispatch"
        body = {"printer_id": "prusa-core-one+", "start_print": False}
        first = client.post(url, json=body, headers=headers)
        assert first.status_code == 200, first.text
        # Simulate a concurrent request that read the submission before the claim:
        # the conditional claim UPDATE matches zero rows now -> 409.
        with open_db(approval_env) as db:
            db.execute(
                "UPDATE print_submissions SET status = 'submitted' WHERE id = ? AND status = 'queued'",
                (sub_id,),
            )
        # status is 'queued' after a start_print=False dispatch, which is itself
        # rejected by the dispatchable-status guard.
        second = client.post(url, json=body, headers=headers)
        assert second.status_code == 409


def test_part_modification_rejects_blank_material_and_color():
    from pydantic import ValidationError

    from backend.operator_approvals import PartModification

    with pytest.raises(ValidationError):
        PartModification(part_id="p1", material="   ")
    with pytest.raises(ValidationError):
        PartModification(part_id="p1", color="  ")
    mod = PartModification(part_id="p1", material="  PLA  ", color=" black ")
    assert mod.material == "PLA"
    assert mod.color == "black"


def test_dispatch_approved_submission_merges_multiple_copies(approval_env, monkeypatch, tmp_path):
    from pathlib import Path

    from fixture_slicer import fixture_slice_stl

    from backend import printer_gateway
    from backend.batching.gcode import parse_gcode
    from backend.printers.base import UploadResult

    stl_path = Path(__file__).resolve().parent / "stl" / "cube_20mm.stl"
    gcode_bytes = fixture_slice_stl(stl_path, tmp_path / "out").read_bytes()
    parsed = parse_gcode(gcode_bytes.decode("utf-8"))

    sub_id, part_id = _seed_submission(approval_env, with_completed_slice=True)
    with open_db(approval_env) as db:
        db.execute("UPDATE print_submissions SET approval_status = 'approved' WHERE id = ?", (sub_id,))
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

    uploaded: list[bytes] = []

    class FakeAdapter:
        def upload_gcode(self, filename, gcode, *, start_print=False):
            uploaded.append(gcode)
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _db_url, auth_token=None: FakeAdapter(),
    )

    with TestClient(create_app()) as client:
        headers = {"X-CSRF-Token": _login_operator(client), "Origin": "http://testserver"}
        resp = client.post(
            f"/api/operator/approvals/{sub_id}/dispatch",
            json={"printer_id": "prusa-core-one+", "start_print": True},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        batch_id = resp.json()["batch_id"]
        assert len(uploaded) == 1
        assert b"M486 T2" in uploaded[0]

    with open_db(approval_env) as db:
        rows = db.execute(
            "SELECT copy_index, width_mm, height_mm FROM dispatch_batch_items WHERE batch_id = ? ORDER BY copy_index",
            (batch_id,),
        ).fetchall()
        assert [r[0] for r in rows] == [0, 1]
        assert all(r[1] > 0 and r[2] > 0 for r in rows)


def test_operator_queue_endpoint_lists_active_items_and_filters(approval_env):
    printing_sub, printing_part = _seed_submission(
        approval_env, title="Active Bracket", with_completed_slice=True
    )
    queued_sub, _queued_part = _seed_submission(
        approval_env, title="Queued Gear", with_completed_slice=True
    )
    _pending_sub, _pending_part = _seed_submission(
        approval_env, title="Pending Enclosure", with_completed_slice=False
    )
    rejected_sub, _rejected_part = _seed_submission(
        approval_env, title="Rejected Part", with_completed_slice=False
    )
    done_sub, done_part = _seed_submission(
        approval_env, title="Finished Part", with_completed_slice=True
    )

    now_iso = _utc_iso()
    batch_id = str(uuid4())
    with open_db(approval_env) as db:
        db.execute(
            """UPDATE print_submissions
               SET status = 'printing', approval_status = 'approved'
               WHERE id = ?""",
            (printing_sub,),
        )
        db.execute(
            "UPDATE print_submission_parts SET lifecycle_status = 'printing' WHERE id = ?",
            (printing_part,),
        )
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, title, printer_id, printer_model_key, material, color, profile, state,
                    duration_s, submitted_at, started_at, created_at, updated_at)
               VALUES (?, 'Active Bracket', 'prusa-core-one+', 'prusa-core-one+', 'PLA', 'black', 'standard',
                       'printing', 1200, ?, ?, ?, ?)""",
            (batch_id, now_iso, now_iso, now_iso, now_iso),
        )
        db.execute(
            """INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index, outcome)
               VALUES (?, ?, 0, 'printing')""",
            (batch_id, printing_part),
        )
        db.execute(
            """UPDATE print_submissions
               SET status = 'queued', approval_status = 'approved'
               WHERE id = ?""",
            (queued_sub,),
        )
        db.execute(
            "UPDATE print_submissions SET approval_status = 'rejected' WHERE id = ?",
            (rejected_sub,),
        )
        db.execute(
            """UPDATE print_submissions
               SET status = 'picked_up', approval_status = 'approved'
               WHERE id = ?""",
            (done_sub,),
        )
        db.execute(
            "UPDATE print_submission_parts SET lifecycle_status = 'picked_up' WHERE id = ?",
            (done_part,),
        )
        db.commit()

    with TestClient(create_app()) as client:
        assert client.get("/api/operator/queue").status_code == 401
        _login_operator(client)

        all_resp = client.get("/api/operator/queue")
        assert all_resp.status_code == 200
        payload = all_resp.json()
        assert payload["counts"] == {
            "all": 3,
            "printing": 1,
            "queued": 1,
            "pending_approval": 1,
        }
        titles = [item["title"] for item in payload["items"]]
        assert titles == ["Active Bracket", "Queued Gear", "Pending Enclosure"]

        first = payload["items"][0]
        assert first["queue_state"] == "printing"
        assert first["assigned_printer_id"] == "prusa-core-one+"
        assert first["parts"][0]["bbox_x_mm"] == 40.0
        assert first["parts"][0]["slices"][0]["status"] == "completed"
        assert first["parts"][0]["batch"]["batch_state"] == "printing"

        queued_only = client.get("/api/operator/queue?status=queued").json()
        assert [i["title"] for i in queued_only["items"]] == ["Queued Gear"]

        pending_only = client.get("/api/operator/queue?status=pending_approval").json()
        assert [i["title"] for i in pending_only["items"]] == ["Pending Enclosure"]

        dash = client.get("/api/operator/dashboard").json()
        assert dash["queue_count"] == 3


def test_operator_can_set_infill_percent_and_invalidate_slices(approval_env):
    from pydantic import ValidationError

    from backend.operator_approvals import PartModification

    with pytest.raises(ValidationError):
        PartModification(part_id="p1", infill_percent=-1)
    with pytest.raises(ValidationError):
        PartModification(part_id="p1", infill_percent=101)

    sub_id, part_id = _seed_submission(approval_env, with_completed_slice=True)
    with TestClient(create_app()) as client:
        headers = {"X-CSRF-Token": _login_operator(client), "Origin": "http://testserver"}
        res = client.post(
            f"/api/operator/approvals/{sub_id}/approve",
            json={"parts": [{"part_id": part_id, "infill_percent": 35}]},
            headers=headers,
        )
        assert res.status_code == 200, res.text
        assert res.json()["invalidated_slices"] == 1

        listed = client.get("/api/operator/approvals?status=approved").json()
        sub = next(item for item in listed["submissions"] if item["id"] == sub_id)
        assert sub["parts"][0]["infill_percent"] == 35

    with open_db(approval_env) as db:
        row = db.execute(
            "SELECT infill_percent FROM print_submission_parts WHERE id = ?",
            (part_id,),
        ).fetchone()
        assert row is not None and row[0] == 35


def test_dispatch_queues_ready_batch_onto_busy_printer_when_start_print_false(
    approval_env, monkeypatch
):
    from backend import printer_gateway

    sub_id, part_id = _seed_submission(approval_env, with_completed_slice=True)

    def unexpected_adapter(*args, **kwargs):
        pytest.fail("Should not upload live when queuing onto a busy printer")

    monkeypatch.setattr(printer_gateway, "get_adapter_for_printer", unexpected_adapter)

    with open_db(approval_env) as db:
        db.execute(
            "UPDATE print_submissions SET approval_status = 'approved' WHERE id = ?",
            (sub_id,),
        )
        db.execute(
            "UPDATE printers SET status = 'printing', active_batch_id = 'existing-batch' WHERE id = 'prusa-core-one+'"
        )
        db.commit()

    with TestClient(create_app()) as client:
        headers = {"X-CSRF-Token": _login_operator(client), "Origin": "http://testserver"}
        res = client.post(
            f"/api/operator/approvals/{sub_id}/dispatch",
            json={"printer_id": "prusa-core-one+", "start_print": False},
            headers=headers,
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["started"] is False
        assert body["remote_path"] is None
        batch_id = body["batch_id"]

    with open_db(approval_env) as db:
        batch = db.execute(
            "SELECT state, merged_gcode FROM dispatch_batches WHERE id = ?",
            (batch_id,),
        ).fetchone()
        assert batch is not None
        assert batch[0] == "ready"
        assert bytes(batch[1]) == b"; GCODE"
        printer = db.execute(
            "SELECT status, active_batch_id FROM printers WHERE id = 'prusa-core-one+'"
        ).fetchone()
        assert printer is not None
        assert printer[0] == "printing"
        assert printer[1] == "existing-batch"
        part = db.execute(
            "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?",
            (part_id,),
        ).fetchone()
        assert part is not None
        assert part[0] == "queued"


def test_dispatch_without_printer_id_queues_and_starts_dynamically(approval_env, monkeypatch):
    from backend import printer_gateway
    from backend.printers.base import UploadResult

    sub_queue, _ = _seed_submission(approval_env, with_completed_slice=True)
    sub_start, _ = _seed_submission(approval_env, with_completed_slice=True)

    uploaded: list[tuple[str, bool]] = []

    class FakeAdapter:
        def upload_gcode(self, filename, gcode, *, start_print=False):
            uploaded.append((filename, start_print))
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _db_url, auth_token=None: FakeAdapter(),
    )

    with open_db(approval_env) as db:
        db.execute(
            "UPDATE print_submissions SET approval_status = 'approved' WHERE id IN (?, ?)",
            (sub_queue, sub_start),
        )
        # Put all printers into printing; mark prusa-core-one+ with matching loaded filament
        # so dynamic selection picks it over other models.
        db.execute("UPDATE printers SET status = 'printing', active_batch_id = 'busy-batch'")
        db.execute(
            "UPDATE printers SET loaded_material = 'PLA', loaded_color = 'black' WHERE id = 'prusa-core-one+'"
        )
        db.commit()

    with TestClient(create_app()) as client:
        headers = {"X-CSRF-Token": _login_operator(client), "Origin": "http://testserver"}
        q_resp = client.post(
            f"/api/operator/approvals/{sub_queue}/dispatch",
            json={"start_print": False},
            headers=headers,
        )
        assert q_resp.status_code == 200, q_resp.text
        q_body = q_resp.json()
        assert q_body["started"] is False
        assert q_body["printer_id"] is None
        assert q_body["printer_model_key"] is not None
        assert len(uploaded) == 0

        with open_db(approval_env) as db:
            b = db.execute(
                "SELECT printer_id, printer_model_key, state FROM dispatch_batches WHERE id = ?",
                (q_body["batch_id"],),
            ).fetchone()
            assert b is not None
            assert b[0] is None
            assert b[1] == q_body["printer_model_key"]
            assert b[2] == "ready"
            db.execute(
                "UPDATE printers SET status = 'available', active_batch_id = NULL WHERE id = 'prusa-core-one+'"
            )
            db.commit()

        s_resp = client.post(
            f"/api/operator/approvals/{sub_start}/dispatch",
            json={"start_print": True},
            headers=headers,
        )
        assert s_resp.status_code == 200, s_resp.text
        s_body = s_resp.json()
        assert s_body["started"] is True
        assert s_body["printer_id"] == "prusa-core-one+"
        assert len(uploaded) == 1
        assert uploaded[0][1] is True


def test_approve_automatically_slices_for_all_makerspace_printers(
    approval_env, monkeypatch
):
    from pathlib import Path

    from fixture_slicer import fixture_slice_stl

    from backend import slice_worker

    stl_bytes = (Path(__file__).resolve().parent / "stl" / "cube_20mm.stl").read_bytes()
    sub_id, part_id = _seed_submission(approval_env, with_completed_slice=False)
    with open_db(approval_env) as db:
        db.execute(
            "UPDATE print_submission_parts SET model = ? WHERE id = ?",
            (stl_bytes, part_id),
        )
        db.commit()

    def fake_slice_stl(
        stl_path,
        output_dir,
        *,
        profile="standard",
        printer="prusa-mk4",
        material="PLA",
        settings=None,
        datadir=None,
        filaments=None,
        working_dir=None,
    ):
        return fixture_slice_stl(stl_path, output_dir)

    monkeypatch.setattr(slice_worker, "slice_stl", fake_slice_stl)

    with TestClient(create_app()) as client:
        headers = {"X-CSRF-Token": _login_operator(client), "Origin": "http://testserver"}
        resp = client.post(
            f"/api/operator/approvals/{sub_id}/approve",
            json={"parts": []},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

    with open_db(approval_env) as db:
        models = {
            row[0]
            for row in db.execute(
                "SELECT printer_model_key FROM part_slices WHERE part_id = ? AND status = 'completed'",
                (part_id,),
            ).fetchall()
        }
        assert "prusa-core-one+" in models
        assert "bambu-h2d-pro" in models


def test_cancel_queued_submission_removes_from_queue(approval_env):
    sub_id, part_id = _seed_submission(approval_env, with_completed_slice=True)
    with open_db(approval_env) as db:
        db.execute(
            "UPDATE print_submissions SET approval_status = 'approved', status = 'queued' WHERE id = ?",
            (sub_id,),
        )
        db.commit()

    with TestClient(create_app()) as client:
        headers = {"X-CSRF-Token": _login_operator(client), "Origin": "http://testserver"}
        q_before = client.get("/api/operator/queue").json()["items"]
        assert any(item["id"] == sub_id for item in q_before)

        res = client.post(
            f"/api/operator/queue/{sub_id}/cancel",
            json={"reason": "Student requested removal"},
            headers=headers,
        )
        assert res.status_code == 200, res.text
        assert res.json()["status"] == "canceled"

        q_after = client.get("/api/operator/queue").json()["items"]
        assert not any(item["id"] == sub_id for item in q_after)

        # Second cancel returns 409
        dup = client.post(
            f"/api/operator/queue/{sub_id}/cancel",
            json={"reason": "Again"},
            headers=headers,
        )
        assert dup.status_code == 409

    with open_db(approval_env) as db:
        part = db.execute(
            "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?",
            (part_id,),
        ).fetchone()
        assert part == ("canceled",)


def test_approve_waits_for_empty_approval_list_and_force_dispatch_overrides(
    approval_env, monkeypatch, tmp_path
):
    from pathlib import Path

    from fixture_slicer import fixture_slice_stl

    from backend import printer_gateway, slice_worker
    from backend.batching.gcode import parse_gcode
    from backend.printers.base import UploadResult

    stl_path = Path(__file__).resolve().parent / "stl" / "cube_20mm.stl"
    stl_bytes = stl_path.read_bytes()
    gcode_bytes = fixture_slice_stl(stl_path, tmp_path / "out").read_bytes()
    parsed = parse_gcode(gcode_bytes.decode("utf-8"))

    sub_a, part_a = _seed_submission(approval_env, with_completed_slice=False)
    sub_b, part_b = _seed_submission(approval_env, with_completed_slice=False)
    with open_db(approval_env) as db:
        db.execute(
            "UPDATE print_submission_parts SET model = ? WHERE id IN (?, ?)",
            (stl_bytes, part_a, part_b),
        )
        db.execute(
            "INSERT INTO printer_connections (printer_id, provider, transport, config, credentials, enabled, updated_at) "
            "VALUES ('prusa-core-one+', 'prusa_link', 'direct', '{\"base_url\":\"http://127.0.0.1\"}', '{\"api_key\":\"k\"}', 1, '2026-12-08T00:00:00Z')"
        )
        db.commit()

    def fake_slice_stl(stl_p, output_dir, **_kwargs):
        return fixture_slice_stl(stl_p, output_dir)

    uploaded: list[bytes] = []

    class FakeAdapter:
        def upload_gcode(self, filename, gcode, *, start_print=False):
            uploaded.append(gcode)
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(slice_worker, "slice_stl", fake_slice_stl)
    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _db_url, auth_token=None: FakeAdapter(),
    )
    monkeypatch.setattr(
        printer_gateway,
        "refresh_printer",
        lambda _pid, _db_url, auth_token=None: None,
    )
    assert parsed.footprint is not None

    with TestClient(create_app()) as client:
        headers = {"X-CSRF-Token": _login_operator(client), "Origin": "http://testserver"}
        # Approve A while B is still pending -> slices A, does NOT dispatch yet
        r1 = client.post(
            f"/api/operator/approvals/{sub_a}/approve",
            json={"parts": []},
            headers=headers,
        )
        assert r1.status_code == 200, r1.text
        assert len(uploaded) == 0

        # Force dispatch while B is still pending -> dispatches A immediately
        rf = client.post("/api/operator/queue/schedule", headers=headers)
        assert rf.status_code == 200, rf.text
        assert len(rf.json()["dispatched"]) == 1
        assert rf.json()["dispatched"][0]["submission_id"] == sub_a
        assert len(uploaded) == 1

        # Reset printer to available, then approve B (last pending) -> auto-dispatches B
        with open_db(approval_env) as db:
            db.execute(
                "UPDATE printers SET status = 'available', active_batch_id = NULL WHERE id = 'prusa-core-one+'"
            )
            db.commit()
        r2 = client.post(
            f"/api/operator/approvals/{sub_b}/approve",
            json={"parts": []},
            headers=headers,
        )
        assert r2.status_code == 200, r2.text
        assert len(uploaded) == 2


def test_schedule_waits_while_another_submission_is_slicing(
    approval_env, monkeypatch, tmp_path
):
    from pathlib import Path

    from fixture_slicer import fixture_slice_stl

    from backend import dispatch_worker, printer_gateway
    from backend.batching.gcode import parse_gcode
    from backend.printers.base import UploadResult

    stl_path = Path(__file__).resolve().parent / "stl" / "cube_20mm.stl"
    gcode_bytes = fixture_slice_stl(stl_path, tmp_path / "out").read_bytes()
    parsed = parse_gcode(gcode_bytes.decode("utf-8"))

    sub_ready, part_ready = _seed_submission(approval_env, with_completed_slice=True)
    sub_slicing, _part_slicing = _seed_submission(approval_env, with_completed_slice=False)

    with open_db(approval_env) as db:
        db.execute(
            "UPDATE print_submissions SET approval_status = 'approved', status = 'submitted' WHERE id = ?",
            (sub_ready,),
        )
        db.execute(
            "UPDATE print_submissions SET approval_status = 'approved', status = 'slicing' WHERE id = ?",
            (sub_slicing,),
        )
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
                part_ready,
            ),
        )
        db.execute(
            "INSERT INTO printer_connections (printer_id, provider, transport, config, credentials, enabled, updated_at) "
            "VALUES ('prusa-core-one+', 'prusa_link', 'direct', '{\"base_url\":\"http://127.0.0.1\"}', '{\"api_key\":\"k\"}', 1, '2026-12-08T00:00:00Z')"
        )
        db.commit()

    uploaded: list[bytes] = []

    class FakeAdapter:
        def upload_gcode(self, filename, gcode, *, start_print=False):
            uploaded.append(gcode)
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _db_url, auth_token=None: FakeAdapter(),
    )
    monkeypatch.setattr(
        printer_gateway,
        "refresh_printer",
        lambda _pid, _db_url, auth_token=None: None,
    )

    # While sub_slicing is still in status='slicing', force=False must NOT dispatch sub_ready.
    res = dispatch_worker.schedule_and_dispatch_printers(approval_env, force=False)
    assert res == []
    assert len(uploaded) == 0

    # Once sub_slicing finishes slicing (status='submitted'), schedule_and_dispatch_printers dispatches.
    with open_db(approval_env) as db:
        db.execute(
            "UPDATE print_submissions SET status = 'submitted' WHERE id = ?",
            (sub_slicing,),
        )
        db.commit()
    res2 = dispatch_worker.schedule_and_dispatch_printers(approval_env, force=False)
    assert len(res2) == 1
    assert len(uploaded) == 1


def test_approve_accepts_large_scale_percent_and_records_member_id(approval_env):
    sub_id, part_id = _seed_submission(approval_env)

    with TestClient(create_app()) as client:
        headers = {"X-CSRF-Token": _login_operator(client), "Origin": "http://testserver"}
        res = client.post(
            f"/api/operator/approvals/{sub_id}/approve",
            json={"parts": [{"part_id": part_id, "scale_percent": 2000}]},
            headers=headers,
        )
        assert res.status_code == 200, res.text
        assert res.json()["submission"]["parts"][0]["scale_percent"] == 2000.0

    with open_db(approval_env) as db:
        audit_member_id = db.execute(
            "SELECT member_id FROM audit_events WHERE entity_id = ? AND event_type = 'submission_approved'",
            (sub_id,),
        ).fetchone()[0]
        assert audit_member_id is not None


def test_cancel_queued_submission_on_shared_ready_batch_resets_other_submission(approval_env):
    sub_a, part_a = _seed_submission(approval_env, title="Sub A", with_completed_slice=True)
    sub_b, part_b = _seed_submission(approval_env, title="Sub B", with_completed_slice=True)
    now_iso = _utc_iso()
    batch_id = str(uuid4())
    with open_db(approval_env) as db:
        db.execute(
            "UPDATE print_submissions SET approval_status = 'approved', status = 'queued' WHERE id IN (?, ?)",
            (sub_a, sub_b),
        )
        db.execute(
            "UPDATE print_submission_parts SET lifecycle_status = 'queued' WHERE id IN (?, ?)",
            (part_a, part_b),
        )
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color, profile,
                    state, initial_priority, submitted_at, created_at, updated_at)
               VALUES (?, NULL, 'prusa-core-one+', 'Shared Ready', 'PLA', 'black', 'standard',
                       'ready', 0, ?, ?, ?)""",
            (batch_id, now_iso, now_iso, now_iso),
        )
        db.execute(
            "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index) VALUES (?, ?, 0), (?, ?, 0)",
            (batch_id, part_a, batch_id, part_b),
        )
        db.commit()

    with TestClient(create_app()) as client:
        headers = {"X-CSRF-Token": _login_operator(client), "Origin": "http://testserver"}
        res = client.post(
            f"/api/operator/queue/{sub_a}/cancel",
            json={"reason": "Drop A"},
            headers=headers,
        )
        assert res.status_code == 200, res.text

    with open_db(approval_env) as db:
        assert db.execute(
            "SELECT state FROM dispatch_batches WHERE id = ?", (batch_id,)
        ).fetchone() == ("canceled",)
        assert db.execute(
            "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?", (part_b,)
        ).fetchone() == ("submitted",)
        assert db.execute(
            "SELECT status FROM print_submissions WHERE id = ?", (sub_b,)
        ).fetchone() == ("submitted",)


def test_dispatch_upload_only_claims_pending_and_handles_pack_error_and_phase2_guard(
    approval_env, monkeypatch
):
    from backend import operator_approvals, printer_gateway
    from backend.printers.base import UploadResult

    # 1) Upload-only (start_print=False on available printer) claims dispatch_pending then releases.
    sub_id, _part_id = _seed_submission(approval_env, with_completed_slice=True)
    with open_db(approval_env) as db:
        db.execute(
            "UPDATE print_submissions SET approval_status = 'approved' WHERE id = ?",
            (sub_id,),
        )
        db.commit()

    seen_status: list[str] = []

    class InspectingAdapter:
        def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
            with open_db(approval_env) as check_db:
                status, active_batch = check_db.execute(
                    "SELECT status, active_batch_id FROM printers WHERE id = 'prusa-core-one+'"
                ).fetchone()
                seen_status.append(status)
                assert active_batch is not None
            return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

        def close(self):
            pass

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda _pid, _url, auth_token=None: InspectingAdapter(),
    )
    monkeypatch.setattr(
        printer_gateway,
        "refresh_printer",
        lambda _pid, _url, auth_token=None: None,
    )

    with TestClient(create_app()) as client:
        headers = {"X-CSRF-Token": _login_operator(client), "Origin": "http://testserver"}
        res = client.post(
            f"/api/operator/approvals/{sub_id}/dispatch",
            json={"printer_id": "prusa-core-one+", "start_print": False},
            headers=headers,
        )
        assert res.status_code == 200, res.text
        assert seen_status == ["dispatch_pending"]
        with open_db(approval_env) as db:
            assert db.execute(
                "SELECT status, active_batch_id FROM printers WHERE id = 'prusa-core-one+'"
            ).fetchone() == ("available", None)

        # 2) pack_single_plate ValueError restores part & submission claims and returns 400.
        sub_bad, part_bad = _seed_submission(approval_env, with_completed_slice=True)
        with open_db(approval_env) as db:
            db.execute(
                "UPDATE print_submissions SET approval_status = 'approved' WHERE id = ?",
                (sub_bad,),
            )
            db.commit()

        orig_pack = operator_approvals.pack_single_plate

        def boom_pack(*_args, **_kwargs):
            raise ValueError("Part exceeds bed dimensions")

        monkeypatch.setattr(operator_approvals, "pack_single_plate", boom_pack)
        bad_resp = client.post(
            f"/api/operator/approvals/{sub_bad}/dispatch",
            json={"printer_id": "prusa-core-one+", "start_print": True},
            headers=headers,
        )
        assert bad_resp.status_code == 400
        assert "exceeds bed" in bad_resp.json()["detail"]
        with open_db(approval_env) as db:
            assert db.execute(
                "SELECT status FROM print_submissions WHERE id = ?", (sub_bad,)
            ).fetchone() == ("submitted",)
            assert db.execute(
                "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?", (part_bad,)
            ).fetchone() == ("submitted",)

        # 3) Phase 2 guard skips part/submission/audit/email updates if batch left dispatch_pending.
        monkeypatch.setattr(operator_approvals, "pack_single_plate", orig_pack)
        sub_race, part_race = _seed_submission(approval_env, with_completed_slice=True)
        with open_db(approval_env) as db:
            db.execute(
                "UPDATE print_submissions SET approval_status = 'approved' WHERE id = ?",
                (sub_race,),
            )
            db.commit()

        class CancelingAdapter:
            def upload_gcode(self, filename: str, gcode: bytes, *, start_print: bool = False):
                with open_db(approval_env) as race_db:
                    race_db.execute(
                        "UPDATE dispatch_batches SET state = 'canceled' WHERE state = 'dispatch_pending'"
                    )
                    race_db.commit()
                return UploadResult(remote_path=f"/usb/{filename}", started=start_print, raw={})

            def close(self):
                pass

        monkeypatch.setattr(
            printer_gateway,
            "get_adapter_for_printer",
            lambda _pid, _url, auth_token=None: CancelingAdapter(),
        )
        race_resp = client.post(
            f"/api/operator/approvals/{sub_race}/dispatch",
            json={"printer_id": "prusa-core-one+", "start_print": True},
            headers=headers,
        )
        assert race_resp.status_code == 409
        with open_db(approval_env) as db:
            assert db.execute(
                "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?", (part_race,)
            ).fetchone() == ("queued",)
            assert db.execute(
                "SELECT COUNT(*) FROM audit_events WHERE entity_id = ? AND event_type = 'submission_dispatched'",
                (sub_race,),
            ).fetchone() == (0,)
            assert db.execute(
                "SELECT COUNT(*) FROM notification_outbox WHERE part_id = ? AND event_type = 'printing'",
                (part_race,),
            ).fetchone() == (0,)


def test_cancel_queued_submission_ignores_completed_batch_for_multicopy_part(approval_env):
    sub_a, part_a = _seed_submission(approval_env, title="Sub A", with_completed_slice=True)
    sub_b, part_b = _seed_submission(approval_env, title="Sub B", with_completed_slice=True)
    now_iso = _utc_iso()
    done_batch_id = str(uuid4())
    ready_batch_id = str(uuid4())
    with open_db(approval_env) as db:
        db.execute(
            "UPDATE print_submissions SET approval_status = 'approved', status = 'queued' WHERE id IN (?, ?)",
            (sub_a, sub_b),
        )
        db.execute("UPDATE print_submission_parts SET copies = 2, lifecycle_status = 'queued' WHERE id = ?", (part_b,))
        db.execute("UPDATE print_submission_parts SET lifecycle_status = 'queued' WHERE id = ?", (part_a,))
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color, profile,
                    state, initial_priority, submitted_at, created_at, updated_at)
               VALUES (?, 'prusa-core-one+', 'prusa-core-one+', 'Completed Copy', 'PLA', 'black',
                       'standard', 'completed', 0, ?, ?, ?)""",
            (done_batch_id, now_iso, now_iso, now_iso),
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
            (ready_batch_id, now_iso, now_iso, now_iso),
        )
        db.execute(
            "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index) VALUES (?, ?, 0), (?, ?, 1)",
            (ready_batch_id, part_a, ready_batch_id, part_b),
        )
        db.commit()

    with TestClient(create_app()) as client:
        headers = {"X-CSRF-Token": _login_operator(client), "Origin": "http://testserver"}
        res = client.post(
            f"/api/operator/queue/{sub_a}/cancel",
            json={"reason": "Drop A"},
            headers=headers,
        )
        assert res.status_code == 200, res.text

    with open_db(approval_env) as db:
        assert db.execute(
            "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?", (part_b,)
        ).fetchone() == ("submitted",)
        assert db.execute(
            "SELECT status FROM print_submissions WHERE id = ?", (sub_b,)
        ).fetchone() == ("submitted",)
