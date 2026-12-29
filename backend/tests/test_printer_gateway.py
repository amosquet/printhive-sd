"""Unit and integration tests for edge_relay and printer_gateway."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from backend import edge_relay
from backend.db import apply_drizzle_migrations, open_db
from backend.printer_gateway import (
    DEFAULT_EDGE_NODE_URL,
    EdgeTunnelAdapter,
    delete_connection_spec,
    dispatch_command,
    dispatch_pending_commands,
    edge_node_url,
    edge_relay_token,
    get_adapter_for_printer,
    load_connection_spec,
    redact_connection_spec,
    refresh_all_printers,
    refresh_printer,
    upsert_connection_spec,
)
from backend.printers.base import (
    BasePrinterAdapter,
    PrinterAuthError,
    PrinterCommandError,
    PrinterConfigError,
    PrinterConnectionSpec,
    PrinterUnavailableError,
    Telemetry,
    UploadResult,
)


def _setup_db(tmp_path: Path) -> str:
    db_path = tmp_path / "gateway.db"
    db_url = f"file:{db_path}"
    apply_drizzle_migrations(db_url)
    return db_url


def _seed_printer(
    db_url: str,
    printer_id: str = "printer-1",
    *,
    status: str = "available",
    bed_clear: int = 1,
    active_batch_id: str | None = None,
) -> None:
    with open_db(db_url) as db:
        db.execute(
            """
            INSERT INTO printers (
                id, name, model_key, manufacturer,
                bed_x_mm, bed_y_mm, bed_z_mm,
                status, bed_clear, active_batch_id
            ) VALUES (?, ?, 'prusa-core-one+', 'Prusa Research', 250, 220, 270, ?, ?, ?)
            """,
            (printer_id, f"Printer {printer_id}", status, bed_clear, active_batch_id),
        )


def _seed_batch(
    db_url: str,
    batch_id: str,
    printer_id: str,
    *,
    state: str = "dispatch_pending",
    merged_gcode: bytes | None = b"G28\nG1 X10 Y10\n",
) -> None:
    with open_db(db_url) as db:
        db.execute(
            """
            INSERT INTO dispatch_batches (
                id, printer_id, printer_model_key, material, color, profile,
                state, merged_gcode, submitted_at
            ) VALUES (?, ?, 'prusa-core-one+', 'PLA', 'Black', '0.20mm', ?, ?, '2026-12-07T00:00:00Z')
            """,
            (batch_id, printer_id, state, merged_gcode),
        )


def _asgi_mock_transport(app: Any) -> httpx.MockTransport:
    """Wrap FastAPI TestClient in a synchronous httpx.MockTransport."""
    client = TestClient(app)

    def handler(request: httpx.Request) -> httpx.Response:
        resp = client.request(
            request.method,
            str(request.url),
            headers=dict(request.headers),
            content=request.content,
        )
        return httpx.Response(
            status_code=resp.status_code,
            headers=resp.headers,
            content=resp.content,
        )

    return httpx.MockTransport(handler)


@dataclass
class _FakeBambuMqtt:
    status_report: dict[str, Any] = field(default_factory=dict)
    status_error: Exception | None = None

    def request_status(self, **_kwargs: Any) -> dict[str, Any]:
        if self.status_error is not None:
            raise self.status_error
        return self.status_report

    def publish_command(self, **_kwargs: Any) -> None:
        return None


class _StubAdapter(BasePrinterAdapter):
    provider = "prusa_link"

    def __init__(
        self,
        *,
        telemetry: Telemetry | None = None,
        error: Exception | None = None,
    ) -> None:
        self._telemetry = telemetry or Telemetry(
            state="available", nozzle_c=25.0, bed_c=24.0
        )
        self._error = error
        self.commands: list[tuple[str, dict[str, Any] | None]] = []
        self.uploads: list[tuple[str, bytes, bool]] = []
        self.closed = False

    def fetch_telemetry(self) -> Telemetry:
        if self._error is not None:
            raise self._error
        return self._telemetry

    def send_command(
        self, command_type: str, payload: dict[str, Any] | None = None
    ) -> None:
        if self._error is not None:
            raise self._error
        self.commands.append((command_type, payload))

    def upload_gcode(
        self, filename: str, gcode: bytes, *, start_print: bool = False
    ) -> UploadResult:
        if self._error is not None:
            raise self._error
        self.uploads.append((filename, gcode, start_print))
        return UploadResult(remote_path=f"/usb/{filename}", started=start_print)

    def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# Edge relay auth & health
# ---------------------------------------------------------------------------


def test_edge_relay_auth_503_when_token_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EDGE_RELAY_TOKEN", raising=False)
    client = TestClient(edge_relay.app)
    resp = client.get("/health", headers={"Authorization": "Bearer anything"})
    assert resp.status_code == 503


def test_edge_relay_auth_401_missing_and_wrong_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EDGE_RELAY_TOKEN", "top-secret-token")
    client = TestClient(edge_relay.app)

    assert client.get("/health").status_code == 401
    assert (
        client.get("/health", headers={"Authorization": "Basic abc"}).status_code == 401
    )
    assert (
        client.get("/health", headers={"Authorization": "Bearer wrong"}).status_code
        == 401
    )

    ok = client.get(
        "/health", headers={"Authorization": "Bearer top-secret-token"}
    )
    assert ok.status_code == 200
    assert ok.json() == {"status": "ok"}


# ---------------------------------------------------------------------------
# Edge relay forwarding & error mapping
# ---------------------------------------------------------------------------


def test_edge_relay_404_when_unconfigured_or_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_url = _setup_db(tmp_path)
    _seed_printer(db_url, "p-disabled")
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-disabled",
            provider="prusa_link",
            transport="direct",
            config={"base_url": "http://prusa.local"},
            credentials={"api_key": "k"},
            enabled=False,
        ),
        db_url,
    )
    monkeypatch.setenv("TURSO_DATABASE_URL", db_url)
    monkeypatch.setenv("EDGE_RELAY_TOKEN", "relay-tok")
    client = TestClient(edge_relay.app)
    headers = {"Authorization": "Bearer relay-tok"}

    r1 = client.get("/relay/printers/missing/telemetry", headers=headers)
    assert r1.status_code == 404
    assert r1.json()["error_code"] == "not_configured"

    r2 = client.get("/relay/printers/p-disabled/telemetry", headers=headers)
    assert r2.status_code == 404
    assert r2.json()["error_code"] == "not_configured"


@pytest.mark.parametrize(
    ("exc", "expected_status", "expected_code"),
    [
        (PrinterConfigError("bad config"), 400, "config_error"),
        (PrinterAuthError("bad creds"), 502, "auth_failed"),
        (PrinterUnavailableError("offline"), 502, "unavailable"),
        (PrinterCommandError("bad cmd"), 422, "command_error"),
    ],
)
def test_edge_relay_error_mapping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exc: Exception,
    expected_status: int,
    expected_code: str,
) -> None:
    db_url = _setup_db(tmp_path)
    _seed_printer(db_url, "p-err")
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-err",
            provider="prusa_link",
            transport="direct",
            config={"base_url": "http://prusa.local"},
            credentials={"api_key": "k"},
        ),
        db_url,
    )
    monkeypatch.setenv("TURSO_DATABASE_URL", db_url)
    monkeypatch.setenv("EDGE_RELAY_TOKEN", "relay-tok")

    stub = _StubAdapter(error=exc)
    monkeypatch.setattr(edge_relay, "build_adapter", lambda _spec: stub)

    client = TestClient(edge_relay.app)
    resp = client.get(
        "/relay/printers/p-err/telemetry",
        headers={"Authorization": "Bearer relay-tok"},
    )
    assert resp.status_code == expected_status
    assert resp.json()["error_code"] == expected_code
    assert str(exc) in resp.json()["detail"]
    assert stub.closed is True


def test_edge_relay_invalid_base64_returns_422(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_url = _setup_db(tmp_path)
    _seed_printer(db_url, "p-b64")
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-b64",
            provider="prusa_link",
            transport="direct",
            config={"base_url": "http://prusa.local"},
            credentials={"api_key": "k"},
        ),
        db_url,
    )
    monkeypatch.setenv("TURSO_DATABASE_URL", db_url)
    monkeypatch.setenv("EDGE_RELAY_TOKEN", "relay-tok")
    monkeypatch.setattr(edge_relay, "build_adapter", lambda _spec: _StubAdapter())

    client = TestClient(edge_relay.app)
    resp = client.post(
        "/relay/printers/p-b64/upload",
        headers={"Authorization": "Bearer relay-tok"},
        json={"filename": "part.gcode", "gcode_b64": "!!!not-base64!!!"},
    )
    assert resp.status_code == 422
    assert resp.json()["error_code"] == "command_error"


# ---------------------------------------------------------------------------
# EdgeTunnelAdapter end-to-end against edge_relay.app
# ---------------------------------------------------------------------------


def test_edge_tunnel_adapter_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_url = _setup_db(tmp_path)
    _seed_printer(db_url, "p-tunnel")
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-tunnel",
            provider="prusa_link",
            transport="direct",
            config={"base_url": "http://prusa.local"},
            credentials={"api_key": "k"},
        ),
        db_url,
    )
    monkeypatch.setenv("TURSO_DATABASE_URL", db_url)
    monkeypatch.setenv("EDGE_RELAY_TOKEN", "relay-tok")

    stub = _StubAdapter(
        telemetry=Telemetry(
            state="printing",
            progress_pct=42.5,
            nozzle_c=215.0,
            bed_c=60.0,
            current_file="benchy.gcode",
        )
    )
    monkeypatch.setattr(edge_relay, "build_adapter", lambda _spec: stub)

    transport = _asgi_mock_transport(edge_relay.app)
    with EdgeTunnelAdapter(
        "p-tunnel",
        "prusa_link",
        base_url="http://edge.local",
        token="relay-tok",
        transport=transport,
    ) as adapter:
        tele = adapter.fetch_telemetry()
        assert tele.state == "printing"
        assert tele.progress_pct == 42.5
        assert tele.current_file == "benchy.gcode"

        gcode_bytes = b";FLAVOR:Marlin\nG28\nG1 X5 Y5\n"
        upload_res = adapter.upload_gcode("benchy.gcode", gcode_bytes, start_print=True)
        assert upload_res.remote_path == "/usb/benchy.gcode"
        assert upload_res.started is True
        assert stub.uploads == [("benchy.gcode", gcode_bytes, True)]

        adapter.send_command(
            "dispatch",
            {"filename": "job.gcode", "gcode": gcode_bytes, "start_print": True},
        )
        assert len(stub.commands) == 1
        cmd_type, cmd_payload = stub.commands[0]
        assert cmd_type == "dispatch"
        assert cmd_payload is not None
        assert cmd_payload["gcode"] == gcode_bytes
        assert "gcode_b64" not in cmd_payload


def test_edge_tunnel_adapter_error_mapping_and_env_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("EDGE_NODE_URL", raising=False)
    monkeypatch.delenv("EDGE_RELAY_TOKEN", raising=False)
    assert edge_node_url() == DEFAULT_EDGE_NODE_URL
    assert edge_relay_token() == ""

    monkeypatch.setenv("EDGE_NODE_URL", "http://relay.tailnet:9700/")
    monkeypatch.setenv("EDGE_RELAY_TOKEN", "abc123")
    assert edge_node_url() == "http://relay.tailnet:9700"
    assert edge_relay_token() == "abc123"

    def raise_transport(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with (
        EdgeTunnelAdapter(
            "p1", "klipper", transport=httpx.MockTransport(raise_transport)
        ) as adapter,
        pytest.raises(PrinterUnavailableError),
    ):
        adapter.fetch_telemetry()

    def return_401(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "bad token"})

    with (
        EdgeTunnelAdapter(
            "p1", "klipper", transport=httpx.MockTransport(return_401)
        ) as adapter,
        pytest.raises(PrinterAuthError, match="bad token"),
    ):
        adapter.fetch_telemetry()

    def return_500(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"detail": "boom"})

    with (
        EdgeTunnelAdapter(
            "p1", "klipper", transport=httpx.MockTransport(return_500)
        ) as adapter,
        pytest.raises(PrinterUnavailableError, match="boom"),
    ):
        adapter.fetch_telemetry()


# ---------------------------------------------------------------------------
# Connection spec CRUD, validation, redaction
# ---------------------------------------------------------------------------


def test_upsert_redact_and_delete_connection_spec(tmp_path: Path) -> None:
    db_url = _setup_db(tmp_path)
    _seed_printer(db_url, "p-crud")

    with pytest.raises(PrinterConfigError):
        upsert_connection_spec(
            PrinterConnectionSpec(
                printer_id="p-crud",
                provider="prusa_link",
                transport="direct",
                config={},
                credentials={},
            ),
            db_url,
        )

    saved = upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-crud",
            provider="prusa_link",
            transport="direct",
            config={"base_url": "http://192.168.1.50"},
            credentials={"api_key": "super-secret-value"},
        ),
        db_url,
    )
    assert saved.credentials == {"api_key": "super-secret-value"}

    redacted = redact_connection_spec(saved)
    assert redacted == {
        "printer_id": "p-crud",
        "provider": "prusa_link",
        "transport": "direct",
        "config": {"base_url": "http://192.168.1.50"},
        "enabled": True,
        "has_credentials": True,
        "credential_keys": ["api_key"],
    }
    assert "super-secret-value" not in json.dumps(redacted)

    preserved = upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-crud",
            provider="prusa_link",
            transport="edge_tunnel",
            config={"base_url": "http://192.168.1.51"},
            credentials={},
        ),
        db_url,
        preserve_credentials=True,
    )
    assert preserved.credentials == {"api_key": "super-secret-value"}
    assert preserved.transport == "edge_tunnel"

    loaded = load_connection_spec("p-crud", db_url)
    assert loaded is not None
    assert loaded.config["base_url"] == "http://192.168.1.51"

    assert delete_connection_spec("p-crud", db_url) is True
    assert delete_connection_spec("p-crud", db_url) is False
    assert load_connection_spec("p-crud", db_url) is None


# ---------------------------------------------------------------------------
# refresh_printer & refresh_all_printers
# ---------------------------------------------------------------------------


def test_refresh_printer_direct_providers_and_batch_transitions(
    tmp_path: Path,
) -> None:
    db_url = _setup_db(tmp_path)

    # 1. Prusa Connect: transitions batch from dispatch_pending -> printing
    _seed_printer(db_url, "p-connect", active_batch_id="batch-1")
    _seed_batch(db_url, "batch-1", "p-connect", state="dispatch_pending")
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-connect",
            provider="prusa_connect",
            transport="direct",
            config={"connect_printer_id": "pc-123"},
            credentials={"access_token": "pc-tok"},
        ),
        db_url,
    )
    pc_transport = httpx.MockTransport(
        lambda _req: httpx.Response(
            200,
            json={
                "state": "PRINTING",
                "temp_nozzle": 210.0,
                "temp_bed": 60.0,
                "job": {"progress": 33.0},
            },
        )
    )
    tele = refresh_printer("p-connect", db_url, http_transport=pc_transport)
    assert tele is not None
    assert tele.state == "printing"

    with open_db(db_url) as db:
        p_row = db.execute(
            "SELECT status, relay_connected, nozzle_temp_c, bed_temp_c, progress_pct, version "
            "FROM printers WHERE id = 'p-connect'"
        ).fetchone()
        b_row = db.execute(
            "SELECT state, started_at, version FROM dispatch_batches WHERE id = 'batch-1'"
        ).fetchone()
    assert p_row[0] == "printing"
    assert p_row[1] == 1
    assert p_row[2] == 210.0
    assert p_row[3] == 60.0
    assert p_row[4] == 33.0
    assert p_row[5] == 2
    assert b_row[0] == "printing"
    assert b_row[1] is not None
    assert b_row[2] == 2

    # 2. Klipper: transitions batch from printing -> awaiting_clearance & clears bed_clear
    _seed_printer(db_url, "p-klipper", bed_clear=1, active_batch_id="batch-2")
    _seed_batch(db_url, "batch-2", "p-klipper", state="printing")
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-klipper",
            provider="klipper",
            transport="direct",
            config={"base_url": "http://klipper.local"},
            credentials={},
        ),
        db_url,
    )
    klipper_transport = httpx.MockTransport(
        lambda _req: httpx.Response(
            200,
            json={
                "result": {
                    "status": {
                        "print_stats": {"state": "complete", "filename": "part.gcode"},
                        "extruder": {"temperature": 40.0, "target": 0.0},
                        "heater_bed": {"temperature": 30.0, "target": 0.0},
                        "display_status": {"progress": 1.0},
                    }
                }
            },
        )
    )
    tele_k = refresh_printer("p-klipper", db_url, http_transport=klipper_transport)
    assert tele_k is not None
    assert tele_k.state == "finished_needs_clearing"

    with open_db(db_url) as db:
        p_k = db.execute(
            "SELECT status, bed_clear FROM printers WHERE id = 'p-klipper'"
        ).fetchone()
        b_k = db.execute(
            "SELECT state, finished_at FROM dispatch_batches WHERE id = 'batch-2'"
        ).fetchone()
    assert p_k == ("finished_needs_clearing", 0)
    assert b_k[0] == "awaiting_clearance"
    assert b_k[1] is not None

    # 3. Bambu Lab
    _seed_printer(db_url, "p-bambu")
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-bambu",
            provider="bambu",
            transport="direct",
            config={"host": "192.168.1.90", "serial": "01S00A000000001"},
            credentials={"access_code": "12345678"},
        ),
        db_url,
    )
    fake_mqtt = _FakeBambuMqtt(
        status_report={
            "print": {
                "gcode_state": "IDLE",
                "nozzle_temper": 28.0,
                "bed_temper": 25.0,
            }
        }
    )
    tele_b = refresh_printer("p-bambu", db_url, mqtt_transport=fake_mqtt)
    assert tele_b is not None
    assert tele_b.state == "available"


def test_refresh_printer_tunneled_prusa_link_and_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_url = _setup_db(tmp_path)
    _seed_printer(db_url, "p-edge")
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-edge",
            provider="prusa_link",
            transport="edge_tunnel",
            config={"base_url": "http://prusa-lan.local"},
            credentials={"api_key": "lan-key"},
        ),
        db_url,
    )
    monkeypatch.setenv("TURSO_DATABASE_URL", db_url)
    monkeypatch.setenv("EDGE_RELAY_TOKEN", "relay-tok")
    monkeypatch.setenv("EDGE_NODE_URL", "http://edge.local")

    stub = _StubAdapter(
        telemetry=Telemetry(state="available", nozzle_c=24.0, bed_c=23.0)
    )
    monkeypatch.setattr(edge_relay, "build_adapter", lambda _spec: stub)
    transport = _asgi_mock_transport(edge_relay.app)

    tele = refresh_printer("p-edge", db_url, http_transport=transport)
    assert tele is not None
    assert tele.state == "available"

    # Outage marks relay_connected = 0 and returns None
    monkeypatch.setattr(
        edge_relay,
        "build_adapter",
        lambda _spec: _StubAdapter(error=PrinterUnavailableError("LAN timeout")),
    )
    outage = refresh_printer("p-edge", db_url, http_transport=transport)
    assert outage is None
    with open_db(db_url) as db:
        rc = db.execute(
            "SELECT relay_connected FROM printers WHERE id = 'p-edge'"
        ).fetchone()[0]
    assert rc == 0

    # Unconfigured printer returns None quietly
    assert refresh_printer("does-not-exist", db_url) is None


def test_refresh_printer_moves_printing_batch_to_clearance_when_printer_stops(
    tmp_path: Path,
) -> None:
    db_url = _setup_db(tmp_path)
    _seed_printer(db_url, "p-stopped")
    with open_db(db_url) as db:
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color, profile,
                    state, submitted_at, started_at)
               VALUES ('batch-stopped', 'p-stopped', 'prusa-core-one+', 'Clip',
                       'PLA', 'black', 'standard', 'printing',
                       '2026-12-07T23:00:00.000Z', '2026-12-07T23:01:00.000Z')"""
        )
        db.execute(
            "UPDATE printers SET status = 'printing', active_batch_id = 'batch-stopped' WHERE id = 'p-stopped'"
        )
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-stopped",
            provider="prusa_link",
            transport="direct",
            config={"base_url": "http://printer.local", "auth_type": "api_key"},
            credentials={"api_key": "k"},
        ),
        db_url,
    )
    stopped_transport = httpx.MockTransport(
        lambda _req: httpx.Response(
            200,
            json={"printer": {"state": "STOPPED", "temp_nozzle": 40.0, "temp_bed": 30.0}},
        )
    )
    tele = refresh_printer("p-stopped", db_url, http_transport=stopped_transport)
    assert tele is not None
    with open_db(db_url) as db:
        assert db.execute("SELECT status, bed_clear FROM printers WHERE id = 'p-stopped'").fetchone() == (
            "finished_needs_clearing",
            0,
        )
        assert db.execute("SELECT state, finished_at FROM dispatch_batches WHERE id = 'batch-stopped'").fetchone()[0] == (
            "awaiting_clearance"
        )


def test_refresh_all_printers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_url = _setup_db(tmp_path)
    assert refresh_all_printers(db_url) == {}

    _seed_printer(db_url, "p1")
    _seed_printer(db_url, "p2")
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p1",
            provider="klipper",
            transport="direct",
            config={"base_url": "http://k1.local"},
        ),
        db_url,
    )
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p2",
            provider="klipper",
            transport="direct",
            config={"base_url": "http://k2.local"},
        ),
        db_url,
    )

    monkeypatch.setattr(
        "backend.printer_gateway.refresh_printer",
        lambda pid, _url, auth_token=None: (
            Telemetry(state="available") if pid == "p1" else None
        ),
    )
    summary = refresh_all_printers(db_url)
    assert summary == {"p1": True, "p2": False}


# ---------------------------------------------------------------------------
# dispatch_command & dispatch_pending_commands
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("second_status", ["approved", "pending", "rejected"])
def test_dispatch_pending_commands_attaches_gcode_and_records_status(
    tmp_path: Path, second_status: str,
) -> None:
    db_url = _setup_db(tmp_path)
    _seed_printer(db_url, "p-cmd")
    gcode_blob = b"G28\nM104 S210\n"
    _seed_batch(db_url, "batch-cmd", "p-cmd", state="ready", merged_gcode=gcode_blob)
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-cmd",
            provider="prusa_link",
            transport="direct",
            config={"base_url": "http://prusa.local"},
            credentials={"api_key": "k"},
        ),
        db_url,
    )

    with open_db(db_url) as db:
        for part_id, approval in (("approved", "approved"), ("second", second_status)):
            db.execute(
                """INSERT INTO print_submissions (id, title, email, request_hash, approval_status)
                   VALUES (?, 'Test', 'student@test.invalid', ?, ?)""",
                (part_id, part_id, approval),
            )
            db.execute(
                """INSERT INTO print_submission_parts
                   (id, submission_id, position, filename, file_size_bytes, file_sha256, model,
                    profile, material, color, supports, units, scale_percent, copies, mirror, rotation)
                   VALUES (?, ?, 0, 'part.stl', 1, 'test', X'00',
                           'standard', 'PLA', 'black', 'operator', 'mm', 100, 1, 0, '[]')""",
                (part_id, part_id),
            )
            db.execute(
                "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index) VALUES ('batch-cmd', ?, 0)",
                (part_id,),
            )
        db.execute(
            """
            INSERT INTO printer_commands (
                id, printer_id, batch_id, command_type, status, idempotency_key, payload, created_at
            ) VALUES
                ('cmd-1', 'p-cmd', 'batch-cmd', 'dispatch', 'pending', 'idem-1', '{"start_print": true}', '2026-12-07T00:00:01Z'),
                ('cmd-2', 'p-cmd', NULL, 'pause', 'pending', 'idem-2', '{}', '2026-12-07T00:00:02Z')
            """
        )

    seen_requests: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((request.method, request.url.path, request.content))
        if request.url.path == "/api/v1/files/usb/batch-cmd.gcode":
            return httpx.Response(201, json={})
        if request.url.path == "/api/v1/job":
            # Fail the pause command with 409/400 -> PrinterCommandError
            return httpx.Response(409, json={"message": "No active job"})
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handler)
    results = dispatch_pending_commands("p-cmd", db_url, http_transport=transport)

    if second_status != "approved":
        assert [result["id"] for result in results] == ["cmd-2"]
        assert not any(method == "PUT" for method, _, _ in seen_requests)
        return

    assert len(results) == 2
    assert results[0] == {
        "id": "cmd-1",
        "command_type": "dispatch",
        "status": "acknowledged",
        "error": None,
    }
    assert results[1]["id"] == "cmd-2"
    assert results[1]["command_type"] == "pause"
    assert results[1]["status"] == "failed"
    assert results[1]["error"]

    # Verify gcode bytes were actually uploaded
    assert any(
        method == "PUT" and path == "/api/v1/files/usb/batch-cmd.gcode" and body == gcode_blob
        for method, path, body in seen_requests
    )

    with open_db(db_url) as db:
        rows = db.execute(
            "SELECT id, status, acknowledged_at FROM printer_commands ORDER BY id"
        ).fetchall()
    assert rows[0][0] == "cmd-1"
    assert rows[0][1] == "acknowledged"
    assert rows[0][2] is not None
    assert rows[1][0] == "cmd-2"
    assert rows[1][1] == "failed"
    assert rows[1][2] is None


def test_get_adapter_and_dispatch_command_unconfigured(tmp_path: Path) -> None:
    db_url = _setup_db(tmp_path)
    with pytest.raises(PrinterUnavailableError):
        get_adapter_for_printer("missing", db_url)
    with pytest.raises(PrinterUnavailableError):
        dispatch_command("missing", "pause", {}, db_url)


def test_gateway_and_edge_relay_camera_snapshot(tmp_path: Path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from backend import edge_relay
    from backend.printer_gateway import fetch_printer_camera_snapshot
    from backend.printers.base import CameraFrame

    db_url = _setup_db(tmp_path)
    monkeypatch.setenv("TURSO_DATABASE_URL", db_url)
    monkeypatch.setenv("EDGE_RELAY_TOKEN", "relay-cam-secret")
    _seed_printer(db_url, "cam-direct")
    _seed_printer(db_url, "cam-tunnel")

    # 1. Explicit printers.camera_stream_url override
    with open_db(db_url) as db:
        db.execute(
            "UPDATE printers SET camera_stream_url = ? WHERE id = ?",
            ("http://cam.local/snap.jpg", "cam-direct"),
        )

    def http_cam_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "http://cam.local/snap.jpg":
            return httpx.Response(200, content=b"\xff\xd8\xff\xe0URL", headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    frame = fetch_printer_camera_snapshot(
        "cam-direct", db_url, http_transport=httpx.MockTransport(http_cam_handler)
    )
    assert frame is not None
    assert frame.content == b"\xff\xd8\xff\xe0URL"

    # 2. Edge tunnel -> edge_relay.app -> adapter.fetch_camera_snapshot()
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="cam-tunnel",
            provider="prusa_link",
            transport="edge_tunnel",
            config={"base_url": "http://prusa.local", "auth_type": "api_key"},
            credentials={"api_key": "k"},
        ),
        db_url,
    )

    class StubRelayAdapter:
        def fetch_camera_snapshot(self) -> CameraFrame | None:
            return CameraFrame(content=b"\xff\xd8\xff\xe0RELAY", content_type="image/jpeg")

        def close(self) -> None:
            pass

    monkeypatch.setattr(edge_relay, "build_adapter", lambda spec: StubRelayAdapter())
    relay_client = TestClient(edge_relay.app)

    def relay_transport(request: httpx.Request) -> httpx.Response:
        resp = relay_client.request(
            request.method,
            str(request.url.path),
            headers=dict(request.headers),
            content=request.content,
        )
        return httpx.Response(resp.status_code, content=resp.content, headers=dict(resp.headers))

    tunneled = fetch_printer_camera_snapshot(
        "cam-tunnel", db_url, http_transport=httpx.MockTransport(relay_transport)
    )
    assert tunneled is not None
    assert tunneled.content == b"\xff\xd8\xff\xe0RELAY"


def test_edge_tunnel_camera_never_dials_lan_camera_url_directly(tmp_path: Path) -> None:
    """An edge_tunnel printer with printers.camera_stream_url must route via the relay."""
    from backend.printer_gateway import fetch_printer_camera_snapshot

    db_url = _setup_db(tmp_path)
    _seed_printer(db_url, "cam-edge-lan")
    with open_db(db_url) as db:
        db.execute(
            "UPDATE printers SET camera_stream_url = ? WHERE id = ?",
            ("http://192.168.1.50/webcam/?action=snapshot", "cam-edge-lan"),
        )
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="cam-edge-lan",
            provider="klipper",
            transport="edge_tunnel",
            config={"base_url": "http://192.168.1.99:7125"},
            credentials={},
        ),
        db_url,
    )

    direct_dialed = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal direct_dialed
        url = str(request.url)
        if "192.168.1.50" in url:
            direct_dialed = True
            return httpx.Response(200, content=b"DIRECT-LAN", headers={"content-type": "image/jpeg"})
        if url.endswith("/relay/printers/cam-edge-lan/camera/snapshot"):
            return httpx.Response(200, content=b"\xff\xd8\xff\xe0VIA-RELAY", headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    frame = fetch_printer_camera_snapshot(
        "cam-edge-lan", db_url, http_transport=httpx.MockTransport(handler)
    )
    assert frame is not None
    assert frame.content == b"\xff\xd8\xff\xe0VIA-RELAY"
    assert direct_dialed is False


def test_edge_tunnel_camera_rejects_svg_from_relay(tmp_path: Path) -> None:
    from backend.printer_gateway import fetch_printer_camera_snapshot

    db_url = _setup_db(tmp_path)
    _seed_printer(db_url, "cam-edge-svg")
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="cam-edge-svg",
            provider="klipper",
            transport="edge_tunnel",
            config={"base_url": "http://192.168.1.99:7125"},
            credentials={},
        ),
        db_url,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/relay/printers/cam-edge-svg/camera/snapshot"):
            return httpx.Response(
                200,
                content=b"<svg><script>alert(1)</script></svg>",
                headers={"content-type": "image/svg+xml"},
            )
        return httpx.Response(404)

    with pytest.raises(PrinterUnavailableError):
        fetch_printer_camera_snapshot(
            "cam-edge-svg", db_url, http_transport=httpx.MockTransport(handler)
        )


def test_dispatch_pending_commands_claims_rows_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each command row is claimed (status 'sending') before it is sent."""
    from backend import printer_gateway

    db_url = _setup_db(tmp_path)
    _seed_printer(db_url, "p-claim")
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-claim",
            provider="prusa_link",
            transport="direct",
            config={"base_url": "http://prusa.local"},
            credentials={"api_key": "k"},
        ),
        db_url,
    )
    with open_db(db_url) as db:
        db.execute(
            """INSERT INTO printer_commands
               (id, printer_id, batch_id, command_type, status, idempotency_key, payload, created_at)
               VALUES ('cmd-a', 'p-claim', NULL, 'pause', 'pending', 'idem-a', '{}', '2026-12-07T00:00:01Z')"""
        )

    statuses_at_send: list[str] = []

    def fake_dispatch_command(printer_id, command_type, payload, db_url, auth_token=None, **kwargs):
        with open_db(db_url) as db:
            row = db.execute(
                "SELECT status FROM printer_commands WHERE id = 'cmd-a'"
            ).fetchone()
            statuses_at_send.append(row[0])

    monkeypatch.setattr(printer_gateway, "dispatch_command", fake_dispatch_command)
    results = dispatch_pending_commands("p-claim", db_url)
    assert statuses_at_send == ["sending"]
    assert results[0]["status"] == "acknowledged"

    # A row already claimed by a concurrent caller is skipped entirely.
    with open_db(db_url) as db:
        db.execute(
            """INSERT INTO printer_commands
               (id, printer_id, batch_id, command_type, status, idempotency_key, payload, created_at)
               VALUES ('cmd-b', 'p-claim', NULL, 'pause', 'sending', 'idem-b', '{}', '2026-12-07T00:00:02Z')"""
        )
    sent_b = []

    def spy_dispatch_command(printer_id, command_type, payload, db_url, auth_token=None, **kwargs):
        sent_b.append(command_type)

    monkeypatch.setattr(printer_gateway, "dispatch_command", spy_dispatch_command)
    assert dispatch_pending_commands("p-claim", db_url) == []
    assert sent_b == []


def test_upsert_connection_spec_preserves_redacted_camera_url_when_rotating_credentials(
    tmp_path: Path,
) -> None:
    """Rotating connection credentials with preserve_credentials=True must not clobber camera_url."""
    db_url = _setup_db(tmp_path)
    _seed_printer(db_url, "p-cam-rot")

    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-cam-rot",
            provider="prusa_link",
            transport="direct",
            config={
                "base_url": "http://192.168.1.50",
                "camera_url": "rtsp://cam:real-secret@192.168.1.50:554/stream",
            },
            credentials={"api_key": "old-key"},
        ),
        db_url,
    )

    rotated = upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-cam-rot",
            provider="prusa_link",
            transport="direct",
            config={
                "base_url": "http://192.168.1.51",
                "camera_url": "rtsp://cam:***@192.168.1.50:554/stream",
            },
            credentials={"api_key": "new-key"},
        ),
        db_url,
        preserve_credentials=True,
    )
    assert rotated.credentials == {"api_key": "new-key"}
    assert rotated.config["camera_url"] == "rtsp://cam:real-secret@192.168.1.50:554/stream"

    loaded = load_connection_spec("p-cam-rot", db_url)
    assert loaded is not None
    assert loaded.credentials == {"api_key": "new-key"}
    assert loaded.config["camera_url"] == "rtsp://cam:real-secret@192.168.1.50:554/stream"

    updated_cam = upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-cam-rot",
            provider="prusa_link",
            transport="direct",
            config={
                "base_url": "http://192.168.1.51",
                "camera_url": "rtsp://cam:updated-secret@192.168.1.50:554/stream",
            },
            credentials={},
        ),
        db_url,
        preserve_credentials=True,
    )
    assert updated_cam.credentials == {"api_key": "new-key"}
    assert updated_cam.config["camera_url"] == "rtsp://cam:updated-secret@192.168.1.50:554/stream"


def test_dispatch_pending_commands_normalizes_command_type_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Uppercase/padded command_type (e.g. ' START ') must still attach batch G-code."""
    from backend import printer_gateway

    db_url = _setup_db(tmp_path)
    _seed_printer(db_url, "p-norm")
    gcode_blob = b"G28\nM104 S210\n"
    _seed_batch(db_url, "batch-norm", "p-norm", state="ready", merged_gcode=gcode_blob)
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-norm",
            provider="prusa_link",
            transport="direct",
            config={"base_url": "http://prusa.local"},
            credentials={"api_key": "k"},
        ),
        db_url,
    )
    with open_db(db_url) as db:
        db.execute(
            "INSERT INTO print_submissions (id, title, email, request_hash, approval_status) VALUES ('s-norm', 'T', 's@t.invalid', 's-norm', 'approved')"
        )
        db.execute(
            """INSERT INTO print_submission_parts
               (id, submission_id, position, filename, file_size_bytes, file_sha256, model,
                profile, material, color, supports, units, scale_percent, copies, mirror, rotation)
               VALUES ('part-norm', 's-norm', 0, 'part.stl', 1, 'test', X'00',
                       'standard', 'PLA', 'black', 'operator', 'mm', 100, 1, 0, '[]')"""
        )
        db.execute(
            "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index) VALUES ('batch-norm', 'part-norm', 0)"
        )
        db.execute(
            """INSERT INTO printer_commands
               (id, printer_id, batch_id, command_type, status, idempotency_key, payload, created_at)
               VALUES ('cmd-norm', 'p-norm', 'batch-norm', '  START  ', 'pending', 'idem-norm', '{}', '2026-12-07T00:00:01Z')"""
        )

    sent: list[tuple[str, dict[str, Any]]] = []

    def fake_dispatch_command(printer_id, command_type, payload, db_url, auth_token=None, **kwargs):
        sent.append((command_type, payload))

    monkeypatch.setattr(printer_gateway, "dispatch_command", fake_dispatch_command)
    results = dispatch_pending_commands("p-norm", db_url)
    assert len(results) == 1
    assert results[0]["status"] == "acknowledged"
    assert sent and sent[0][0] == "  START  "
    assert sent[0][1].get("gcode") == gcode_blob
    assert sent[0][1].get("filename") == "batch-norm.gcode"


def test_edge_tunnel_camera_snapshot_rejects_svg_content_type(tmp_path: Path, monkeypatch) -> None:
    """EdgeTunnelAdapter must not relabel or pass through non-raster content types."""
    from backend.printer_gateway import EdgeTunnelAdapter
    from backend.printers.base import PrinterUnavailableError

    monkeypatch.setenv("EDGE_RELAY_TOKEN", "relay-cam-secret")

    def svg_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"<svg><script>alert(1)</script></svg>",
            headers={"content-type": "image/svg+xml"},
        )

    with EdgeTunnelAdapter(
        "cam-tunnel-svg",
        "prusa_link",
        base_url="http://relay.local",
        token="t",
        transport=httpx.MockTransport(svg_handler),
    ) as adapter, pytest.raises(PrinterUnavailableError, match="Unexpected camera content-type"):
        adapter.fetch_camera_snapshot()


def test_dispatch_pending_commands_reaps_only_stale_sending_started_at(
    tmp_path: Path, monkeypatch
) -> None:
    from datetime import UTC, datetime, timedelta

    from backend.printer_gateway import _utc_iso, dispatch_pending_commands

    db_url = _setup_db(tmp_path)
    _seed_printer(db_url, "p-reap")
    upsert_connection_spec(
        PrinterConnectionSpec(
            printer_id="p-reap",
            provider="prusa_link",
            transport="direct",
            config={"base_url": "http://prusa.local"},
            credentials={"api_key": "k"},
        ),
        db_url,
    )
    old_created = _utc_iso(datetime.now(UTC) - timedelta(minutes=20))
    old_started = _utc_iso(datetime.now(UTC) - timedelta(minutes=10))
    recent_started = _utc_iso(datetime.now(UTC) - timedelta(seconds=30))

    with open_db(db_url) as db:
        # 1) Old created_at, recent sending_started_at -> must NOT be reaped.
        db.execute(
            """INSERT INTO printer_commands (id, printer_id, command_type, status, idempotency_key, payload, created_at)
               VALUES ('cmd-recent', 'p-reap', 'pause', 'sending', 'k-recent', ?, ?)""",
            (json.dumps({"sending_started_at": recent_started}), old_created),
        )
        # 2) Old created_at, no sending_started_at -> skip reap.
        db.execute(
            """INSERT INTO printer_commands (id, printer_id, command_type, status, idempotency_key, payload, created_at)
               VALUES ('cmd-absent', 'p-reap', 'pause', 'sending', 'k-absent', '{}', ?)""",
            (old_created,),
        )
        # 3) Old sending_started_at -> MUST be reaped.
        db.execute(
            """INSERT INTO printer_commands (id, printer_id, command_type, status, idempotency_key, payload, created_at)
               VALUES ('cmd-stale', 'p-reap', 'pause', 'sending', 'k-stale', ?, ?)""",
            (json.dumps({"sending_started_at": old_started}), old_created),
        )
        # 4) Pending command with old created_at -> claimed cleanly, sending_started_at not leaked to adapter.
        db.execute(
            """INSERT INTO printer_commands (id, printer_id, command_type, status, idempotency_key, payload, created_at)
               VALUES ('cmd-pend', 'p-reap', 'pause', 'pending', 'k-pend', '{"reason":"op"}', ?)""",
            (old_created,),
        )

    sent_payloads: list[dict | None] = []

    class FakeAdapter:
        def send_command(self, _cmd, payload=None):
            sent_payloads.append(payload)

        def close(self):
            pass

    monkeypatch.setattr(
        "backend.printer_gateway.get_adapter_for_printer",
        lambda *_a, **_kw: FakeAdapter(),
    )
    results = dispatch_pending_commands("p-reap", db_url)
    assert [r["id"] for r in results] == ["cmd-pend"]
    assert sent_payloads == [{"reason": "op"}]

    with open_db(db_url) as db:
        statuses = dict(
            db.execute("SELECT id, status FROM printer_commands").fetchall()
        )
    assert statuses == {
        "cmd-recent": "sending",
        "cmd-absent": "sending",
        "cmd-stale": "failed",
        "cmd-pend": "acknowledged",
    }


def test_edge_relay_upload_rejects_oversized_content_length(monkeypatch) -> None:
    from backend.edge_relay import _MAX_UPLOAD_B64_CHARS
    from backend.edge_relay import app as relay_app

    monkeypatch.setenv("EDGE_RELAY_TOKEN", "relay-secret")
    with TestClient(relay_app) as client:
        resp = client.post(
            "/relay/printers/p1/upload",
            content=b"{}",
            headers={
                "Authorization": "Bearer relay-secret",
                "Content-Type": "application/json",
                "Content-Length": str(_MAX_UPLOAD_B64_CHARS + 100000),
            },
        )
        assert resp.status_code == 413


def test_dns_block_cache_cap_and_no_oserror_caching(monkeypatch) -> None:
    import socket

    from backend.printers import base

    base._DNS_BLOCK_CACHE.clear()
    calls = 0

    def failing_getaddrinfo(_host, _port):
        nonlocal calls
        calls += 1
        raise OSError("temporary dns failure")

    monkeypatch.setattr(socket, "getaddrinfo", failing_getaddrinfo)
    base._check_host_not_metadata("flaky.example.org", "Camera URL")
    assert "flaky.example.org" not in base._DNS_BLOCK_CACHE
    assert calls == 1

    def ok_getaddrinfo(_host, _port):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.50", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", ok_getaddrinfo)
    for i in range(base._DNS_CACHE_MAX_SIZE + 50):
        base._check_host_not_metadata(f"printer-{i}.lan.org", "Camera URL")
    assert len(base._DNS_BLOCK_CACHE) <= base._DNS_CACHE_MAX_SIZE
    base._DNS_BLOCK_CACHE.clear()
