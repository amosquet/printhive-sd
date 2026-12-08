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


def test_reject_requires_message_blocks_eligibility_and_surfaces_in_my_prints(approval_env):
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
