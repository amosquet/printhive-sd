"""Tests for camera error redaction, URL validation, and maintenance preservation."""

from __future__ import annotations

import subprocess
from unittest.mock import patch

import httpx
import pytest

from backend import printer_gateway
from backend.db import apply_drizzle_migrations, open_db
from backend.operator_api import _utc_iso, seed_operator_defaults
from backend.printers.base import (
    PrinterConfigError,
    PrinterConnectionSpec,
    PrinterUnavailableError,
    Telemetry,
    capture_rtsp_snapshot,
    fetch_http_snapshot,
    validate_http_url,
)


def test_capture_rtsp_snapshot_does_not_leak_credentials_from_ffmpeg_stderr():
    secret_url = "rtsps://bblp:SUPER_SECRET_ACCESS_CODE@192.168.1.50:322/streaming/live/1"
    fake_proc = subprocess.CompletedProcess(
        args=["ffmpeg"],
        returncode=1,
        stdout=b"",
        stderr=f"Error opening input {secret_url}: Connection refused".encode(),
    )
    with (
        patch("backend.printers.base.shutil.which", return_value="/usr/bin/ffmpeg"),
        patch("backend.printers.base.subprocess.run", return_value=fake_proc),
        pytest.raises(PrinterUnavailableError) as exc_info,
    ):
        capture_rtsp_snapshot(secret_url)

    assert "SUPER_SECRET_ACCESS_CODE" not in str(exc_info.value)


def test_fetch_http_snapshot_does_not_leak_credentials_on_transport_error():
    secret_url = "http://admin:TOP_SECRET_PW@192.168.1.50/webcam/?action=snapshot"

    def fail_transport(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Failed connecting to {secret_url}")

    with pytest.raises(PrinterUnavailableError) as exc_info:
        fetch_http_snapshot(secret_url, transport=httpx.MockTransport(fail_transport))

    assert "TOP_SECRET_PW" not in str(exc_info.value)


def test_validate_http_url_rejects_missing_scheme_or_credentials():
    assert validate_http_url("http://192.168.1.50:7125", "Klipper base_url") == "http://192.168.1.50:7125"
    with pytest.raises(PrinterConfigError):
        validate_http_url("172.20.10.9", "Klipper base_url")
    with pytest.raises(PrinterConfigError):
        validate_http_url("ftp://192.168.1.50", "Klipper base_url")
    with pytest.raises(PrinterConfigError):
        validate_http_url("http://user:pass@192.168.1.50", "Klipper base_url")


def test_refresh_printer_preserves_maintenance_and_redacts_camera_url(tmp_path, monkeypatch):
    db_url = f"file:{tmp_path / 'maint.db'}"
    apply_drizzle_migrations(db_url)
    now = _utc_iso()
    with open_db(db_url) as db:
        seed_operator_defaults(db)
        db.execute(
            """INSERT INTO printers
                   (id, name, model_key, manufacturer, bed_x_mm, bed_y_mm, bed_z_mm, status, updated_at)
               VALUES ('p1', 'Printer 1', 'prusa-core-one+', 'Prusa', 250, 220, 270, 'maintenance', ?)""",
            (now,),
        )
        db.commit()

    spec = PrinterConnectionSpec(
        printer_id="p1",
        provider="klipper",
        transport="direct",
        config={
            "base_url": "http://192.168.1.99:7125",
            "camera_url": "http://camuser:CAMPASS@192.168.1.99/webcam/?action=snapshot",
        },
        credentials={},
        enabled=True,
    )
    saved = printer_gateway.upsert_connection_spec(spec, db_url)
    redacted = printer_gateway.redact_connection_spec(saved)
    assert "CAMPASS" not in redacted["config"]["camera_url"]
    assert "***" in redacted["config"]["camera_url"]

    class FakeAdapter:
        def fetch_telemetry(self) -> Telemetry:
            return Telemetry(state="available", nozzle_c=25.0, bed_c=24.0)

        def close(self) -> None:
            pass

    monkeypatch.setattr(printer_gateway, "build_adapter", lambda _s, **_kw: FakeAdapter())
    printer_gateway.refresh_printer("p1", db_url)

    with open_db(db_url) as db:
        status = db.execute("SELECT status FROM printers WHERE id = 'p1'").fetchone()[0]
        assert status == "maintenance"
