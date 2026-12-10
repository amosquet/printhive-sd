"""Tests for operator printer-connection CRUD, secret redaction, refresh, and dispatch."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend import printer_gateway
from backend.db import apply_drizzle_migrations, open_db
from backend.operator_api import _utc_iso, hash_password, seed_operator_defaults
from backend.printers.base import BasePrinterAdapter, Telemetry, UploadResult
from backend.submissions import create_app


@pytest.fixture
def operator_db(tmp_path, monkeypatch, seed_test_printers):
    db_path = tmp_path / "operator_conn_test.db"
    url = f"file:{db_path}"
    apply_drizzle_migrations(url)
    monkeypatch.setenv("TURSO_DATABASE_URL", url)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("FRONTEND_ORIGINS", "http://testserver")

    member_id = str(uuid4())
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
               VALUES ('hive', 'op.user', ?, 'Operator', ?, 'operator', 1, 1)""",
            (member_id, hash_password("operator-secret-pw")),
        )
    return url


def _login(client: TestClient) -> dict[str, str]:
    resp = client.post(
        "/api/auth/operator/login",
        json={"username": "op.user", "password": "operator-secret-pw"},
    )
    assert resp.status_code == 200
    csrf = client.cookies.get("printhive_csrf")
    assert csrf
    return {"X-CSRF-Token": csrf, "Origin": "http://testserver"}


def test_put_connection_preflight_and_demoted_operator_session(operator_db):
    path = "/api/operator/printers/prusa-core-one+/connection"
    with TestClient(create_app(), base_url="http://testserver") as client:
        response = client.options(
            path,
            headers={
                "Origin": "http://testserver",
                "Access-Control-Request-Method": "PUT",
                "Access-Control-Request-Headers": "x-csrf-token",
            },
        )
        assert response.status_code == 200
        assert "PUT" in response.headers["access-control-allow-methods"]
        _login(client)
        assert client.get(path).status_code == 200
        with open_db(operator_db) as db:
            db.execute("UPDATE member_identities SET organizer = 0 WHERE subject = 'op.user'")
        assert client.get(path).status_code == 401


def test_connection_endpoints_require_auth_and_csrf(operator_db):
    with TestClient(create_app(), base_url="http://testserver") as client:
        assert (
            client.get("/api/operator/printers/prusa-core-one+/connection").status_code
            == 401
        )
        assert (
            client.put(
                "/api/operator/printers/prusa-core-one+/connection",
                json={
                    "provider": "prusa_link",
                    "transport": "direct",
                    "config": {"base_url": "http://prusa.local"},
                    "credentials": {"api_key": "k"},
                },
            ).status_code
            == 401
        )

        _login(client)
        # Missing CSRF header on mutation
        assert (
            client.put(
                "/api/operator/printers/prusa-core-one+/connection",
                json={
                    "provider": "prusa_link",
                    "transport": "direct",
                    "config": {"base_url": "http://prusa.local"},
                    "credentials": {"api_key": "k"},
                },
            ).status_code
            == 403
        )


def test_connection_crud_all_providers_redacts_secrets_and_preserves_credentials(
    operator_db,
):
    with TestClient(create_app(), base_url="http://testserver") as client:
        headers = _login(client)

        # Unconfigured initially
        empty = client.get("/api/operator/printers/prusa-core-one+/connection")
        assert empty.status_code == 200
        assert empty.json() == {"configured": False, "printer_id": "prusa-core-one+"}

        # Unknown printer -> 404
        assert (
            client.get("/api/operator/printers/does-not-exist/connection").status_code
            == 404
        )

        # Invalid config -> 422
        invalid = client.put(
            "/api/operator/printers/prusa-core-one+/connection",
            headers=headers,
            json={
                "provider": "prusa_link",
                "transport": "direct",
                "config": {},
                "credentials": {},
            },
        )
        assert invalid.status_code == 422

        # Configure all 4 providers (using prusa-core-one+ and bambu-h2d-pro)
        cases = [
            (
                "prusa-core-one+",
                {
                    "provider": "prusa_link",
                    "transport": "edge_tunnel",
                    "config": {"base_url": "http://prusa.local", "auth_type": "api_key"},
                    "credentials": {"api_key": "super-secret-link-key"},
                },
                ["api_key"],
                "super-secret-link-key",
            ),
            (
                "prusa-core-one+",
                {
                    "provider": "prusa_connect",
                    "transport": "direct",
                    "config": {"connect_printer_id": "conn-123"},
                    "credentials": {
                        "client_id": "cid-1",
                        "client_secret": "super-secret-oauth",
                    },
                },
                ["client_id", "client_secret"],
                "super-secret-oauth",
            ),
            (
                "prusa-core-one+",
                {
                    "provider": "klipper",
                    "transport": "edge_tunnel",
                    "config": {
                        "base_url": "http://voron.local:7125",
                        "auth_type": "api_key",
                    },
                    "credentials": {"api_key": "super-secret-moonraker"},
                },
                ["api_key"],
                "super-secret-moonraker",
            ),
            (
                "bambu-h2d-pro",
                {
                    "provider": "bambu",
                    "transport": "edge_tunnel",
                    "config": {"host": "192.168.1.50", "serial": "01P00A0001"},
                    "credentials": {"access_code": "super-secret-bambu"},
                },
                ["access_code"],
                "super-secret-bambu",
            ),
        ]

        for printer_id, body, expected_keys, secret_value in cases:
            put_resp = client.put(
                f"/api/operator/printers/{printer_id}/connection",
                headers=headers,
                json=body,
            )
            assert put_resp.status_code == 200
            data = put_resp.json()
            assert data["configured"] is True
            assert data["provider"] == body["provider"]
            assert data["transport"] == body["transport"]
            assert data["has_credentials"] is True
            assert data["credential_keys"] == expected_keys
            assert "credentials" not in data
            assert secret_value not in json.dumps(data)

            get_resp = client.get(f"/api/operator/printers/{printer_id}/connection")
            assert get_resp.status_code == 200
            assert secret_value not in json.dumps(get_resp.json())

        # Preserve credentials when updating config only
        preserved = client.put(
            "/api/operator/printers/bambu-h2d-pro/connection",
            headers=headers,
            json={
                "provider": "bambu",
                "transport": "direct",
                "config": {"host": "192.168.1.55", "serial": "01P00A0001"},
                "credentials": {},
                "preserve_credentials": True,
            },
        )
        assert preserved.status_code == 200
        assert preserved.json()["has_credentials"] is True
        assert preserved.json()["credential_keys"] == ["access_code"]
        assert "super-secret-bambu" not in json.dumps(preserved.json())

        # Audit events must never contain raw secrets
        with open_db(operator_db) as db:
            events = db.execute(
                "SELECT event_type, details FROM audit_events WHERE event_type LIKE 'printer_connection%'"
            ).fetchall()
        assert len(events) >= 5
        serialized_events = json.dumps(events)
        for secret in (
            "super-secret-link-key",
            "super-secret-oauth",
            "super-secret-moonraker",
            "super-secret-bambu",
        ):
            assert secret not in serialized_events

        # Delete connection
        deleted = client.delete(
            "/api/operator/printers/bambu-h2d-pro/connection",
            headers=headers,
        )
        assert deleted.status_code == 200
        assert deleted.json() == {"ok": True, "deleted": True}
        assert (
            client.get("/api/operator/printers/bambu-h2d-pro/connection").json()[
                "configured"
            ]
            is False
        )


def test_operator_refresh_and_dispatch_pending_endpoints(operator_db, monkeypatch):
    dispatched: list[tuple[str, dict]] = []

    class StubAdapter(BasePrinterAdapter):
        provider = "klipper"

        def fetch_telemetry(self) -> Telemetry:
            return Telemetry(
                state="printing",
                progress_pct=42.5,
                nozzle_c=210.0,
                bed_c=60.0,
                current_file="cube.gcode",
                raw={"source": "stub"},
            )

        def upload_gcode(
            self, filename: str, gcode: bytes, *, start_print: bool = False
        ) -> UploadResult:
            return UploadResult(remote_path=filename, started=start_print)

        def send_command(self, command_type: str, payload=None) -> None:
            dispatched.append((command_type, dict(payload or {})))

    monkeypatch.setattr(
        printer_gateway,
        "get_adapter_for_printer",
        lambda *args, **kwargs: StubAdapter(),
    )
    monkeypatch.setattr(
        printer_gateway,
        "_adapter_from_spec",
        lambda *args, **kwargs: StubAdapter(),
    )

    with open_db(operator_db) as db:
        db.execute(
            """INSERT INTO printer_connections
                   (printer_id, provider, transport, config, credentials, enabled)
               VALUES ('prusa-core-one+', 'klipper', 'direct', ?, '{}', 1)""",
            (json.dumps({"base_url": "http://voron.local:7125"}),),
        )
        cmd_id = str(uuid4())
        db.execute(
            """INSERT INTO printer_commands
                   (id, printer_id, command_type, status, idempotency_key, payload)
               VALUES (?, 'prusa-core-one+', 'hold', 'pending', 'cmd-hold-1', '{}')""",
            (cmd_id,),
        )

    with TestClient(create_app(), base_url="http://testserver") as client:
        headers = _login(client)

        refreshed = client.post(
            "/api/operator/printers/prusa-core-one+/refresh",
            headers=headers,
        )
        assert refreshed.status_code == 200
        body = refreshed.json()
        assert body["refreshed"] is True
        assert body["printer"]["state"] == "printing"
        assert body["printer"]["progress_pct"] == 42.5

        dispatched_resp = client.post(
            "/api/operator/printers/prusa-core-one+/dispatch-pending",
            headers=headers,
        )
        assert dispatched_resp.status_code == 200
        res = dispatched_resp.json()
        assert res["printer_id"] == "prusa-core-one+"
        assert len(res["results"]) == 1
        assert res["results"][0]["status"] == "acknowledged"
        assert dispatched == [("hold", {})]


def test_create_printer_with_connection_and_dashboard_summary(operator_db, monkeypatch):
    monkeypatch.setattr(
        printer_gateway,
        "refresh_printer",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        printer_gateway,
        "refresh_all_printers",
        lambda *args, **kwargs: {},
    )

    with TestClient(create_app(), base_url="http://testserver") as client:
        headers = _login(client)

        # Invalid connection config -> 422 and no orphan printer row created
        bad = client.post(
            "/api/operator/printers",
            headers=headers,
            json={
                "id": "orphan-test",
                "display_name": "Orphan Test",
                "manufacturer": "Prusa Research",
                "connection": {
                    "provider": "prusa_link",
                    "transport": "direct",
                    "config": {},
                    "credentials": {},
                },
            },
        )
        assert bad.status_code == 422
        with open_db(operator_db) as db:
            assert (
                db.execute(
                    "SELECT 1 FROM printers WHERE id = 'orphan-test'"
                ).fetchone()
                is None
            )

        created = client.post(
            "/api/operator/printers",
            headers=headers,
            json={
                "id": "one",
                "display_name": "Prusa Core ONE (one)",
                "model_key": "prusa-core-one+",
                "manufacturer": "Prusa Research",
                "build_width_mm": 250,
                "build_depth_mm": 220,
                "build_height_mm": 270,
                "connection": {
                    "provider": "prusa_link",
                    "transport": "direct",
                    "config": {"base_url": "http://172.20.10.9", "auth_type": "api_key"},
                    "credentials": {"api_key": "secret-live-key"},
                },
            },
        )
        assert created.status_code == 201
        printer = created.json()["printer"]
        assert printer["id"] == "one"
        assert printer["connection"] == {
            "provider": "prusa_link",
            "transport": "direct",
            "config": {"base_url": "http://172.20.10.9", "auth_type": "api_key"},
            "enabled": True,
        }
        assert "secret-live-key" not in json.dumps(created.json())

        # Duplicate ID -> 409
        dup = client.post(
            "/api/operator/printers",
            headers=headers,
            json={
                "id": "one",
                "display_name": "Duplicate",
                "manufacturer": "Prusa Research",
            },
        )
        assert dup.status_code == 409

        # Appears in both /api/operator/printers and /api/operator/dashboard
        printers_list = client.get("/api/operator/printers").json()["printers"]
        one = next(p for p in printers_list if p["id"] == "one")
        assert one["connection"]["provider"] == "prusa_link"
        assert "secret-live-key" not in json.dumps(printers_list)

        dash_printers = client.get("/api/operator/dashboard").json()["printers"]
        dash_one = next(p for p in dash_printers if p["id"] == "one")
        assert dash_one["connection"]["provider"] == "prusa_link"
        assert "secret-live-key" not in json.dumps(dash_printers)


def test_operator_camera_config_redaction_and_snapshot_proxy(operator_db, monkeypatch):
    from backend.printers.base import CameraFrame, PrinterUnavailableError

    with TestClient(create_app(), base_url="http://testserver") as client:
        # Snapshot requires operator auth
        assert (
            client.get("/api/operator/printers/prusa-core-one+/camera/snapshot").status_code
            == 401
        )
        headers = _login(client)

        # Invalid URL scheme -> 422
        bad_cam = client.patch(
            "/api/operator/printers/prusa-core-one+/camera",
            headers=headers,
            json={"camera_stream_url": "file:///etc/passwd"},
        )
        assert bad_cam.status_code == 422

        # Set RTSP URL with credentials -> password redacted in response, _printer_rows, and audit_events
        ok_cam = client.patch(
            "/api/operator/printers/prusa-core-one+/camera",
            headers=headers,
            json={"camera_stream_url": "rtsp://maker:cam-secret@192.168.1.99:554/stream1"},
        )
        assert ok_cam.status_code == 200
        assert ok_cam.json()["camera_stream_url"] == "rtsp://maker:***@192.168.1.99:554/stream1"
        assert "cam-secret" not in json.dumps(ok_cam.json())

        printers_list = client.get("/api/operator/printers").json()["printers"]
        core_one = next(p for p in printers_list if p["id"] == "prusa-core-one+")
        assert core_one["camera_stream_url"] == "rtsp://maker:***@192.168.1.99:554/stream1"
        assert core_one["camera_snapshot_url"] == "/api/operator/printers/prusa-core-one+/camera/snapshot"
        assert "cam-secret" not in json.dumps(printers_list)

        # Snapshot 200 JPEG
        monkeypatch.setattr(
            printer_gateway,
            "fetch_printer_camera_snapshot",
            lambda *args, **kwargs: CameraFrame(content=b"\xff\xd8\xff\xe0OP", content_type="image/jpeg"),
        )
        snap_ok = client.get("/api/operator/printers/prusa-core-one+/camera/snapshot")
        assert snap_ok.status_code == 200
        assert snap_ok.content == b"\xff\xd8\xff\xe0OP"
        assert snap_ok.headers["content-type"].startswith("image/jpeg")

        # Snapshot 204 when no camera feed available
        monkeypatch.setattr(
            printer_gateway,
            "fetch_printer_camera_snapshot",
            lambda *args, **kwargs: None,
        )
        snap_none = client.get("/api/operator/printers/prusa-core-one+/camera/snapshot")
        assert snap_none.status_code == 204

        # Snapshot 502 when camera unreachable
        def raise_unavail(*args, **kwargs):
            raise PrinterUnavailableError("Camera offline")

        monkeypatch.setattr(printer_gateway, "fetch_printer_camera_snapshot", raise_unavail)
        snap_err = client.get("/api/operator/printers/prusa-core-one+/camera/snapshot")
        assert snap_err.status_code == 502


def test_operator_bambu_cloud_connection_and_login_endpoints(operator_db, monkeypatch):
    import backend.printers as printers_pkg

    class StubCloudClient:
        def __init__(self, *, region: str = "us") -> None:
            self.region = region

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            pass

        def request_email_code(self, email: str) -> None:
            pass

        def login(self, email: str, password: str = "", *, code: str | None = None):
            if password == "2fa":
                return {"status": "verification_required", "login_type": "verifyCode"}
            return {"status": "authenticated", "access_token": "bambu-tok", "uid": "4242"}

        def get_uid(self, access_token: str) -> str:
            return "4242"

        def list_bind_devices(self, access_token: str):
            return [
                {
                    "serial": "01P00A0009",
                    "name": "Lab H2D",
                    "model": "H2D Pro",
                    "online": True,
                    "print_status": "IDLE",
                }
            ]

    monkeypatch.setattr(printers_pkg, "BambuCloudClient", StubCloudClient)

    with TestClient(create_app(), base_url="http://testserver") as client:
        headers = _login(client)

        tfa_resp = client.post(
            "/api/operator/bambu-cloud/login",
            headers=headers,
            json={"email": "hive@purdue.edu", "password": "2fa", "region": "us"},
        )
        assert tfa_resp.status_code == 200
        assert tfa_resp.json()["status"] == "verification_required"

        login_resp = client.post(
            "/api/operator/bambu-cloud/login",
            headers=headers,
            json={"email": "hive@purdue.edu", "code": "654321", "region": "us"},
        )
        assert login_resp.status_code == 200
        assert login_resp.json()["uid"] == "4242"
        assert login_resp.json()["devices"][0]["serial"] == "01P00A0009"

        devices_resp = client.post(
            "/api/operator/bambu-cloud/devices",
            headers=headers,
            json={"access_token": "bambu-tok", "region": "us"},
        )
        assert devices_resp.status_code == 200
        assert devices_resp.json()["uid"] == "4242"

        saved = client.put(
            "/api/operator/printers/bambu-h2d-pro/connection",
            headers=headers,
            json={
                "provider": "bambu",
                "transport": "direct",
                "config": {"mode": "cloud", "region": "us", "serial": "01P00A0009"},
                "credentials": {"uid": "4242", "access_token": "bambu-tok"},
            },
        )
        assert saved.status_code == 200
        assert saved.json()["credential_keys"] == ["access_token", "uid"]
        assert "bambu-tok" not in json.dumps(saved.json())


def test_dashboard_reads_cached_telemetry_and_refresh_preserves_maintenance(operator_db, monkeypatch):
    class MockAdapter:
        def fetch_telemetry(self):
            return Telemetry(state="available", bed_c=35)

        def close(self):
            pass

    def unexpected_poll(*args, **kwargs):
        pytest.fail("Dashboard initiated a synchronous hardware poll")

    monkeypatch.setattr(printer_gateway, "_adapter_from_spec", lambda *a, **k: MockAdapter())
    monkeypatch.setattr(printer_gateway, "refresh_all_printers", unexpected_poll)
    with open_db(operator_db) as db:
        db.execute(
            """INSERT INTO printer_connections (printer_id, provider, transport, config, credentials, enabled)
               VALUES ('prusa-core-one+', 'klipper', 'direct', '{"base_url":"http://printer.test"}', '{}', 1)"""
        )
        db.execute("UPDATE printers SET status = 'maintenance', held = 1 WHERE id = 'prusa-core-one+'")
    with TestClient(create_app()) as client:
        headers = _login(client)
        for route in ("/api/operator/dashboard", "/api/operator/printers"):
            response = client.get(route)
            assert response.status_code == 200
            printers = response.json()["printers"]
            assert next(p for p in printers if p["id"] == "prusa-core-one+")["state"] == "maintenance"
        response = client.post("/api/operator/printers/prusa-core-one+/refresh", headers=headers)
        assert response.json()["printer"]["state"] == "maintenance"
        with open_db(operator_db) as db:
            assert db.execute("SELECT bed_temp_c FROM printers WHERE id = 'prusa-core-one+'").fetchone() == (35.0,)


def test_connection_url_redaction_survives_round_trip(operator_db):
    url = "/api/operator/printers/prusa-core-one+/connection"
    payload = {
        "provider": "klipper",
        "config": {
            "base_url": "not-an-absolute-url",
            "camera_url": "rtsp://user:dummy-camera-secret@camera.test/snapshot",
        },
    }
    with TestClient(create_app()) as client:
        headers = _login(client)
        assert client.put(url, headers=headers, json=payload).status_code == 422
        payload["config"]["base_url"] = "http://printer.test"
        save = client.put(url, headers=headers, json=payload)
        assert save.status_code == 200, save.text
        read = client.get(url)
        for response in (save, read):
            assert "dummy-camera-secret" not in response.text
            assert "rtsp://user:***@camera.test/snapshot" in response.text
        payload["config"]["camera_url"] = "rtsp://user:***@camera.test/snapshot"
        payload["preserve_credentials"] = True
        assert client.put(url, headers=headers, json=payload).status_code == 200
    spec = printer_gateway.load_connection_spec("prusa-core-one+", operator_db)
    assert spec.config["camera_url"] == "rtsp://user:dummy-camera-secret@camera.test/snapshot"


def test_operator_delete_printer(operator_db, monkeypatch):
    monkeypatch.setattr(printer_gateway, "refresh_printer", lambda *args, **kwargs: None)
    monkeypatch.setattr(printer_gateway, "refresh_all_printers", lambda *args, **kwargs: {})

    with TestClient(create_app(), base_url="http://testserver") as client:
        assert client.delete("/api/operator/printers/prusa-core-one+").status_code == 401
        headers = _login(client)
        assert (
            client.delete("/api/operator/printers/does-not-exist", headers=headers).status_code
            == 404
        )

        # Create a new printer with a connection, then delete it cleanly.
        created = client.post(
            "/api/operator/printers",
            headers=headers,
            json={
                "id": "temp-printer",
                "display_name": "Temp Printer",
                "manufacturer": "Prusa Research",
                "connection": {
                    "provider": "klipper",
                    "transport": "direct",
                    "config": {"base_url": "http://10.0.0.50", "auth_type": "none"},
                    "credentials": {},
                },
            },
        )
        assert created.status_code == 201

        # Add a completed batch (should survive with printer_id = NULL) and an audit check.
        now_iso = _utc_iso()
        with open_db(operator_db) as db:
            db.execute(
                """INSERT INTO dispatch_batches
                       (id, printer_id, printer_model_key, title, material, color, profile,
                        state, submitted_at, created_at, updated_at)
                   VALUES ('batch-done', 'temp-printer', 'prusa-core-one+', 'Old Job', 'PLA', 'black',
                           'standard', 'completed', ?, ?, ?)""",
                (now_iso, now_iso, now_iso),
            )

        deleted = client.delete("/api/operator/printers/temp-printer", headers=headers)
        assert deleted.status_code == 200, deleted.text
        assert deleted.json() == {"ok": True, "deleted": "temp-printer"}

        printers_list = client.get("/api/operator/printers").json()["printers"]
        assert all(p["id"] != "temp-printer" for p in printers_list)
        dash_printers = client.get("/api/operator/dashboard").json()["printers"]
        assert all(p["id"] != "temp-printer" for p in dash_printers)

        with open_db(operator_db) as db:
            assert db.execute("SELECT 1 FROM printers WHERE id = 'temp-printer'").fetchone() is None
            assert (
                db.execute("SELECT 1 FROM printer_connections WHERE printer_id = 'temp-printer'").fetchone()
                is None
            )
            assert db.execute("SELECT printer_id FROM dispatch_batches WHERE id = 'batch-done'").fetchone() == (
                None,
            )
            audit = db.execute(
                "SELECT event_type FROM audit_events WHERE entity_type = 'printer' AND entity_id = 'temp-printer' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            assert audit == ("printer_deleted",)

        with open_db(operator_db) as db:
            db.execute(
                """INSERT INTO dispatch_batches
                       (id, printer_id, printer_model_key, title, material, color, profile,
                        state, submitted_at, created_at, updated_at)
                   VALUES ('batch-active', 'prusa-core-one+', 'prusa-core-one+', 'Active Print', 'PLA', 'black',
                           'standard', 'printing', ?, ?, ?)""",
                (now_iso, now_iso, now_iso),
            )
            db.execute(
                "UPDATE printers SET status = 'printing', active_batch_id = 'batch-active' WHERE id = 'prusa-core-one+'"
            )
        for status, active_batch_id in (
            ("printing", None),
            ("dispatch_pending", None),
            ("finished_needs_clearing", None),
            ("available", "batch-active"),
        ):
            with open_db(operator_db) as db:
                db.execute(
                    "UPDATE printers SET status = ?, active_batch_id = ? WHERE id = 'prusa-core-one+'",
                    (status, active_batch_id),
                )
            response = client.delete("/api/operator/printers/prusa-core-one+", headers=headers)
            assert response.status_code == 409, response.text
        with open_db(operator_db) as db:
            assert db.execute("SELECT active_batch_id FROM printers WHERE id = 'prusa-core-one+'").fetchone() == (
                "batch-active",
            )
            assert db.execute("SELECT printer_id, state FROM dispatch_batches WHERE id = 'batch-active'").fetchone() == (
                "prusa-core-one+",
                "printing",
            )


def test_operator_edit_printer_settings_and_ip(operator_db, monkeypatch):
    monkeypatch.setattr(printer_gateway, "refresh_printer", lambda *args, **kwargs: None)

    with TestClient(create_app(), base_url="http://testserver") as client:
        assert (
            client.patch(
                "/api/operator/printers/prusa-core-one+",
                json={"display_name": "Updated"},
            ).status_code
            == 401
        )
        headers = _login(client)
        assert (
            client.patch(
                "/api/operator/printers/missing-id",
                headers=headers,
                json={"display_name": "Missing"},
            ).status_code
            == 404
        )

        created = client.post(
            "/api/operator/printers",
            headers=headers,
            json={
                "id": "one",
                "display_name": "Prusa Core ONE (one)",
                "manufacturer": "Prusa Research",
                "model_key": "prusa-core-one+",
                "connection": {
                    "provider": "prusa_link",
                    "transport": "direct",
                    "config": {"base_url": "http://172.20.10.9", "auth_type": "api_key"},
                    "credentials": {"api_key": "keep-this-secret"},
                    "enabled": True,
                },
            },
        )
        assert created.status_code == 201

        patched = client.patch(
            "/api/operator/printers/one",
            headers=headers,
            json={
                "display_name": "Prusa Core ONE (Lab 2)",
                "build_width_mm": 260,
                "connection": {
                    "provider": "prusa_link",
                    "transport": "edge_tunnel",
                    "config": {"base_url": "http://172.20.10.42", "auth_type": "api_key"},
                    "credentials": {},
                    "enabled": True,
                    "preserve_credentials": True,
                },
            },
        )
        assert patched.status_code == 200, patched.text
        updated_printer = patched.json()["printer"]
        assert updated_printer["display_name"] == "Prusa Core ONE (Lab 2)"
        assert updated_printer["build_width_mm"] == 260.0
        assert updated_printer["connection"]["transport"] == "edge_tunnel"
        assert updated_printer["connection"]["config"]["base_url"] == "http://172.20.10.42"

        spec = printer_gateway.load_connection_spec("one", operator_db, include_disabled=True)
        assert spec is not None
        assert spec.config["base_url"] == "http://172.20.10.42"
        assert spec.credentials["api_key"] == "keep-this-secret"


def test_operator_cancel_active_print(operator_db, monkeypatch):
    dispatched_commands: list[tuple[str, str, dict | None]] = []

    def fake_dispatch_command(printer_id, command_type, payload, *args, **kwargs):
        dispatched_commands.append((printer_id, command_type, payload))

    monkeypatch.setattr(printer_gateway, "dispatch_command", fake_dispatch_command)

    now_iso = _utc_iso()
    sub_id = str(uuid4())
    part_id = str(uuid4())
    ready_part_id = str(uuid4())
    batch_id = str(uuid4())
    multi_sub_id = str(uuid4())
    multi_batch_id = str(uuid4())

    with open_db(operator_db) as db:
        db.execute(
            """INSERT INTO printer_connections (printer_id, provider, transport, config, credentials, enabled)
               VALUES ('prusa-core-one+', 'klipper', 'direct', '{"base_url":"http://printer.test"}', '{}', 1)"""
        )
        db.execute(
            """INSERT INTO print_submissions
                   (id, title, email, notes, request_hash, status, approval_status, created_at, updated_at)
               VALUES (?, 'Canceled Print', 'student@purdue.edu', '', 'hash-1', 'printing', 'approved', ?, ?)""",
            (sub_id, now_iso, now_iso),
        )
        db.execute(
            """INSERT INTO print_submission_parts
                   (id, submission_id, position, filename, file_size_bytes, file_sha256, model,
                    profile, material, color, supports, units, scale_percent, copies, mirror,
                    rotation, lifecycle_status, created_at)
               VALUES (?, ?, 0, 'part.stl', 3, 'sha', X'53544c', 'standard', 'PLA', 'black',
                       'none', 'mm', 100, 1, 0, '[1,0,0,0,1,0,0,0,1]', 'printing', ?)""",
            (part_id, sub_id, now_iso),
        )
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color, profile,
                    state, submitted_at, started_at, created_at, updated_at)
               VALUES (?, 'prusa-core-one+', 'prusa-core-one+', 'Canceled Print', 'PLA', 'black',
                       'standard', 'printing', ?, ?, ?, ?)""",
            (batch_id, now_iso, now_iso, now_iso, now_iso),
        )
        db.execute(
            "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index) VALUES (?, ?, 0)",
            (batch_id, part_id),
        )
        db.execute(
            """UPDATE printers
               SET status = 'printing', active_batch_id = ?, progress_pct = 45.0, updated_at = ?
               WHERE id = 'prusa-core-one+'""",
            (batch_id, now_iso),
        )

        # Multi-part submission on second printer where one part is already ready_for_pickup.
        db.execute(
            """INSERT INTO print_submissions
                   (id, title, email, notes, request_hash, status, approval_status, created_at, updated_at)
               VALUES (?, 'Multi Part', 'student2@purdue.edu', '', 'hash-2', 'printing', 'approved', ?, ?)""",
            (multi_sub_id, now_iso, now_iso),
        )
        db.execute(
            """INSERT INTO print_submission_parts
                   (id, submission_id, position, filename, file_size_bytes, file_sha256, model,
                    profile, material, color, supports, units, scale_percent, copies, mirror,
                    rotation, lifecycle_status, current_cubby_code, created_at)
               VALUES (?, ?, 0, 'done.stl', 3, 'sha2', X'53544c', 'standard', 'PLA', 'black',
                       'none', 'mm', 100, 1, 0, '[1,0,0,0,1,0,0,0,1]', 'ready_for_pickup', 'A-01', ?)""",
            (ready_part_id, multi_sub_id, now_iso),
        )
        multi_printing_part = str(uuid4())
        db.execute(
            """INSERT INTO print_submission_parts
                   (id, submission_id, position, filename, file_size_bytes, file_sha256, model,
                    profile, material, color, supports, units, scale_percent, copies, mirror,
                    rotation, lifecycle_status, created_at)
               VALUES (?, ?, 1, 'part2.stl', 3, 'sha3', X'53544c', 'standard', 'PLA', 'black',
                       'none', 'mm', 100, 1, 0, '[1,0,0,0,1,0,0,0,1]', 'printing', ?)""",
            (multi_printing_part, multi_sub_id, now_iso),
        )
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color, profile,
                    state, submitted_at, started_at, created_at, updated_at)
               VALUES (?, 'bambu-h2d-pro', 'bambu-h2d-pro', 'Multi Part', 'PLA', 'black',
                       'standard', 'printing', ?, ?, ?, ?)""",
            (multi_batch_id, now_iso, now_iso, now_iso, now_iso),
        )
        db.execute(
            "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index) VALUES (?, ?, 0)",
            (multi_batch_id, multi_printing_part),
        )
        db.execute(
            """UPDATE printers
               SET status = 'printing', active_batch_id = ?, progress_pct = 12.0, updated_at = ?
               WHERE id = 'bambu-h2d-pro'""",
            (multi_batch_id, now_iso),
        )

    with TestClient(create_app(), base_url="http://testserver") as client:
        assert client.post("/api/operator/printers/prusa-core-one+/cancel").status_code == 401
        headers = _login(client)
        assert (
            client.post("/api/operator/printers/does-not-exist/cancel", headers=headers).status_code
            == 404
        )

        res = client.post(
            "/api/operator/printers/prusa-core-one+/cancel",
            headers=headers,
            json={"reason": "Spaghetti detected"},
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True
        assert body["canceled_batch_id"] == batch_id
        assert body["printer"]["state"] == "available"
        assert body["printer"]["current_plate_id"] is None

        assert dispatched_commands == [
            ("prusa-core-one+", "cancel", {"reason": "Spaghetti detected"})
        ]

        # Calling cancel again when idle returns 409.
        assert (
            client.post("/api/operator/printers/prusa-core-one+/cancel", headers=headers).status_code
            == 409
        )

        # Canceling on second printer (without connection row) preserves ready submission state.
        res2 = client.post("/api/operator/printers/bambu-h2d-pro/cancel", headers=headers)
        assert res2.status_code == 200, res2.text

    with open_db(operator_db) as db:
        assert db.execute("SELECT state, failure_reason FROM dispatch_batches WHERE id = ?", (batch_id,)).fetchone() == (
            "canceled",
            "Spaghetti detected",
        )
        assert db.execute("SELECT lifecycle_status FROM print_submission_parts WHERE id = ?", (part_id,)).fetchone() == (
            "canceled",
        )
        assert db.execute("SELECT status FROM print_submissions WHERE id = ?", (sub_id,)).fetchone() == (
            "canceled",
        )
        assert db.execute("SELECT status FROM print_submissions WHERE id = ?", (multi_sub_id,)).fetchone() == (
            "ready",
        )
        audit = db.execute(
            "SELECT event_type FROM audit_events WHERE entity_type = 'printer' AND entity_id = 'prusa-core-one+' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert audit == ("print_canceled",)


def test_operator_can_set_update_and_clear_loaded_filament(operator_db):
    with TestClient(create_app(), base_url="http://testserver") as client:
        headers = _login(client)

        created = client.post(
            "/api/operator/printers",
            headers=headers,
            json={
                "id": "filament-printer",
                "display_name": "Filament Printer",
                "manufacturer": "Prusa Research",
                "model_key": "prusa-core-one+",
                "loaded_material": "PETG",
                "loaded_color": "Orange",
                "connection": {
                    "provider": "prusa_link",
                    "transport": "direct",
                    "config": {"base_url": "http://192.168.1.90", "auth_type": "api_key"},
                    "credentials": {"api_key": "secret"},
                    "enabled": True,
                },
            },
        )
        assert created.status_code == 201, created.text
        assert created.json()["printer"]["loaded_material"] == "PETG"
        assert created.json()["printer"]["loaded_color"] == "Orange"

        queue_res = client.get("/api/queue")
        assert queue_res.status_code == 200
        q_printer = next(
            p for p in queue_res.json()["printers"] if p["id"] == "filament-printer"
        )
        assert q_printer["loaded_material"] == "PETG"
        assert q_printer["loaded_color"] == "Orange"

        updated = client.patch(
            "/api/operator/printers/filament-printer",
            headers=headers,
            json={"loaded_material": "PLA", "loaded_color": ""},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["printer"]["loaded_material"] == "PLA"
        assert updated.json()["printer"]["loaded_color"] is None


def test_refresh_and_bambu_telemetry_sync_loaded_filament(
    operator_db, monkeypatch
):
    from backend.printers.bambu import BambuAdapter

    class _FakeMqtt:
        def request_status(self, **_kwargs):
            return {
                "print": {
                    "gcode_state": "IDLE",
                    "tray_now": "0",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "0",
                                        "tray_type": "PETG",
                                        "tray_color": "000000FF",
                                    }
                                ],
                            }
                        ]
                    },
                }
            }

    bambu_tele = BambuAdapter(
        host="192.168.1.50",
        serial="01P00A",
        username="bblp",
        access_code="12345678",
        mqtt_transport=_FakeMqtt(),
    ).fetch_telemetry()
    assert bambu_tele.loaded_material == "PETG"
    assert bambu_tele.loaded_color == "Black"

    with open_db(operator_db) as db:
        db.execute(
            "UPDATE printers SET loaded_color = 'Gold' WHERE id = 'prusa-core-one+'"
        )
    printer_gateway.upsert_connection_spec(
        printer_gateway.PrinterConnectionSpec(
            printer_id="prusa-core-one+",
            provider="prusa_link",
            transport="direct",
            config={"base_url": "http://prusa.local", "auth_type": "api_key"},
            credentials={"api_key": "k"},
            enabled=True,
        ),
        operator_db,
    )

    class _Adapter(BasePrinterAdapter):
        def fetch_telemetry(self):
            return Telemetry(state="available", loaded_material="PLA", loaded_color=None)

        def fetch_camera_snapshot(self):
            return None

        def upload_gcode(self, filename, gcode, *, start_print=False):
            return UploadResult(remote_path=filename, started=start_print)

        def send_command(self, command, params=None):
            return {}

    monkeypatch.setattr(printer_gateway, "build_adapter", lambda *a, **kw: _Adapter())
    printer_gateway.refresh_printer("prusa-core-one+", operator_db)
    with open_db(operator_db) as db:
        assert db.execute(
            "SELECT loaded_material, loaded_color FROM printers WHERE id = 'prusa-core-one+'"
        ).fetchone() == ("PLA", "Gold")
