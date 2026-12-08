"""Cross-stack integration tests for operator printer connections and edge relay."""

from __future__ import annotations

from uuid import uuid4

from fastapi.testclient import TestClient

from backend.db import apply_drizzle_migrations, open_db
from backend.operator_api import _utc_iso, hash_password, seed_operator_defaults
from backend.submissions import create_app


def test_operator_connection_validation_redaction_and_maintenance_telemetry(tmp_path, monkeypatch):
    db_url = f"file:{tmp_path / 'printer_integration.db'}"
    apply_drizzle_migrations(db_url)
    monkeypatch.setenv("TURSO_DATABASE_URL", db_url)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("FRONTEND_ORIGINS", "http://testserver")
    monkeypatch.setenv("EDGE_RELAY_TOKEN", "relay-secret-token")

    from backend import printer_gateway
    from backend.printers.base import Telemetry

    class FakeAdapter:
        def fetch_telemetry(self) -> Telemetry:
            return Telemetry(state="available", nozzle_c=24.0, bed_c=23.0)

        def close(self) -> None:
            pass

    monkeypatch.setattr(printer_gateway, "build_adapter", lambda _s, **_kw: FakeAdapter())

    op_id = str(uuid4())
    now = _utc_iso()
    with open_db(db_url) as db:
        seed_operator_defaults(db)
        db.execute("INSERT INTO members (id, created_at, updated_at) VALUES (?, ?, ?)", (op_id, now, now))
        db.execute(
            """INSERT INTO member_identities
                   (provider, subject, member_id, display_name, password_hash, role, organizer, active)
               VALUES ('hive', 'op.int', ?, 'Op Int', ?, 'operator', 1, 1)""",
            (op_id, hash_password("operator-secret-pw")),
        )
        db.execute(
            """INSERT INTO printers
                   (id, name, model_key, manufacturer, bed_x_mm, bed_y_mm, bed_z_mm, status, updated_at)
               VALUES ('p-int', 'Prusa Core ONE+', 'prusa-core-one+', 'Prusa', 250, 220, 270, 'available', ?)""",
            (now,),
        )
        db.commit()

    with TestClient(create_app()) as client:
        login = client.post(
            "/api/auth/operator/login",
            json={"username": "op.int", "password": "operator-secret-pw"},
        )
        assert login.status_code == 200
        headers = {"X-CSRF-Token": login.cookies["printhive_csrf"], "Origin": "http://testserver"}

        # Missing scheme in base_url is rejected with 422.
        bad = client.put(
            "/api/operator/printers/p-int/connection",
            headers=headers,
            json={
                "provider": "klipper",
                "transport": "direct",
                "config": {"base_url": "172.20.10.9"},
                "credentials": {},
                "enabled": True,
            },
        )
        assert bad.status_code == 422

        # Valid connection redacts camera_url password in response.
        good = client.put(
            "/api/operator/printers/p-int/connection",
            headers=headers,
            json={
                "provider": "klipper",
                "transport": "direct",
                "config": {
                    "base_url": "http://172.20.10.9:7125",
                    "camera_url": "http://cam:secretpass@172.20.10.9/webcam/?action=snapshot",
                },
                "credentials": {},
                "enabled": True,
            },
        )
        assert good.status_code == 200, good.text
        assert "secretpass" not in good.text

        # Put printer into maintenance, then refresh via operator endpoint: status stays maintenance.
        maint = client.post(
            "/api/operator/printers/p-int/maintenance",
            headers=headers,
            json={"reason": "Nozzle swap", "idempotency_key": "maint-key-1"},
        )
        assert maint.status_code == 200

        refreshed = client.post(
            "/api/operator/printers/p-int/refresh",
            headers=headers,
        )
        assert refreshed.status_code == 200, refreshed.text
        with open_db(db_url) as db:
            status = db.execute("SELECT status FROM printers WHERE id = 'p-int'").fetchone()[0]
            assert status == "maintenance"

        # Edge relay commands endpoint authenticates with EDGE_RELAY_TOKEN.
        cmds = client.get(
            "/api/edge/printers/p-int/commands",
            headers={"Authorization": "Bearer relay-secret-token"},
        )
        assert cmds.status_code == 200, cmds.text
        assert len(cmds.json()["commands"]) >= 1


def test_camera_url_credential_preserved_and_snapshot_headers(tmp_path, monkeypatch):
    """Redacted camera URLs round-trip without clobbering stored credentials."""
    db_url = f"file:{tmp_path / 'camera_integration.db'}"
    apply_drizzle_migrations(db_url)
    monkeypatch.setenv("TURSO_DATABASE_URL", db_url)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("FRONTEND_ORIGINS", "http://testserver")

    from backend.printers.base import CameraFrame

    op_id = str(uuid4())
    now = _utc_iso()
    with open_db(db_url) as db:
        seed_operator_defaults(db)
        db.execute("INSERT INTO members (id, created_at, updated_at) VALUES (?, ?, ?)", (op_id, now, now))
        db.execute(
            """INSERT INTO member_identities
                   (provider, subject, member_id, display_name, password_hash, role, organizer, active)
               VALUES ('hive', 'op.cam', ?, 'Op Cam', ?, 'operator', 1, 1)""",
            (op_id, hash_password("operator-secret-pw")),
        )
        db.execute(
            """INSERT INTO printers
                   (id, name, model_key, manufacturer, bed_x_mm, bed_y_mm, bed_z_mm, status, updated_at)
               VALUES ('p-cam', 'Prusa Core ONE+', 'prusa-core-one+', 'Prusa', 250, 220, 270, 'available', ?)""",
            (now,),
        )
        db.commit()

    with TestClient(create_app()) as client:
        login = client.post(
            "/api/auth/operator/login",
            json={"username": "op.cam", "password": "operator-secret-pw"},
        )
        assert login.status_code == 200
        headers = {"X-CSRF-Token": login.cookies["printhive_csrf"], "Origin": "http://testserver"}

        original = "rtsp://camuser:CAM_SECRET@192.168.1.50:8554/stream"
        first = client.patch(
            "/api/operator/printers/p-cam/camera",
            headers=headers,
            json={"camera_stream_url": original},
        )
        assert first.status_code == 200, first.text
        assert "CAM_SECRET" not in first.text
        assert first.json()["camera_stream_url"] == "rtsp://camuser:***@192.168.1.50:8554/stream"

        # Re-submitting the redacted value (e.g. confirming the prompt) keeps the stored secret.
        second = client.patch(
            "/api/operator/printers/p-cam/camera",
            headers=headers,
            json={"camera_stream_url": first.json()["camera_stream_url"]},
        )
        assert second.status_code == 200, second.text
        with open_db(db_url) as db:
            stored = db.execute(
                "SELECT camera_stream_url FROM printers WHERE id = 'p-cam'"
            ).fetchone()[0]
        assert stored == original

        # Snapshot endpoint serves frames with nosniff and maps command errors to 502.
        from backend import printer_gateway
        from backend.printers.base import PrinterCommandError

        monkeypatch.setattr(
            printer_gateway,
            "fetch_printer_camera_snapshot",
            lambda *a, **k: CameraFrame(content=b"\xff\xd8\xff\xd9", content_type="image/jpeg"),
        )
        snap = client.get("/api/operator/printers/p-cam/camera/snapshot", headers=headers)
        assert snap.status_code == 200
        assert snap.headers["x-content-type-options"] == "nosniff"
        assert snap.content == b"\xff\xd8\xff\xd9"

        def raise_command_error(*a, **k):
            raise PrinterCommandError("camera snap rejected (400)")

        monkeypatch.setattr(printer_gateway, "fetch_printer_camera_snapshot", raise_command_error)
        failed = client.get("/api/operator/printers/p-cam/camera/snapshot", headers=headers)
        assert failed.status_code == 502
