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
    PrinterCommandError,
    PrinterConfigError,
    PrinterConnectionSpec,
    PrinterUnavailableError,
    Telemetry,
    capture_rtsp_snapshot,
    fetch_http_snapshot,
    normalize_camera_content_type,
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


def test_capture_rtsp_snapshot_redacts_credentials_in_error_detail():
    secret_url = "rtsps://bblp:SUPER_SECRET_ACCESS_CODE@192.168.1.50:322/streaming/live/1"
    fake_proc = subprocess.CompletedProcess(
        args=["ffmpeg"],
        returncode=1,
        stdout=b"",
        stderr=f"rtsp://bblp:OTHER_SECRET@10.0.0.9/x and {secret_url} refused".encode(),
    )
    with (
        patch("backend.printers.base.shutil.which", return_value="/usr/bin/ffmpeg"),
        patch("backend.printers.base.subprocess.run", return_value=fake_proc),
        pytest.raises(PrinterUnavailableError) as exc_info,
    ):
        capture_rtsp_snapshot(secret_url)

    message = str(exc_info.value)
    assert "SUPER_SECRET_ACCESS_CODE" not in message
    assert "OTHER_SECRET" not in message
    assert "***" in message


def test_normalize_camera_content_type_allows_raster_images_only():
    assert normalize_camera_content_type("image/jpeg; charset=binary") == "image/jpeg"
    assert normalize_camera_content_type("IMAGE/PNG") == "image/png"
    assert normalize_camera_content_type(None) == "image/jpeg"
    assert normalize_camera_content_type("image/webp") == "image/webp"
    assert normalize_camera_content_type("image/gif") == "image/gif"
    with pytest.raises(PrinterUnavailableError):
        normalize_camera_content_type("image/svg+xml")
    with pytest.raises(PrinterUnavailableError):
        normalize_camera_content_type("text/html")


def test_fetch_http_snapshot_rejects_svg_content_type():
    def svg_transport(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
            headers={"content-type": "image/svg+xml"},
        )

    with pytest.raises(PrinterUnavailableError) as exc_info:
        fetch_http_snapshot(
            "http://cam.local/snap", transport=httpx.MockTransport(svg_transport)
        )
    assert "svg" in str(exc_info.value)


def test_refresh_printer_marks_relay_disconnected_on_unexpected_adapter_error(tmp_path, monkeypatch):
    db_url = f"file:{tmp_path / 'cmd_err.db'}"
    apply_drizzle_migrations(db_url)
    now = _utc_iso()
    with open_db(db_url) as db:
        seed_operator_defaults(db)
        db.execute(
            """INSERT INTO printers
                   (id, name, model_key, manufacturer, bed_x_mm, bed_y_mm, bed_z_mm, status, relay_connected, updated_at)
               VALUES ('p-cmd', 'Printer CMD', 'prusa-core-one+', 'Prusa', 250, 220, 270, 'available', 1, ?)""",
            (now,),
        )
        db.commit()

    spec = PrinterConnectionSpec(
        printer_id="p-cmd",
        provider="klipper",
        transport="direct",
        config={"base_url": "http://192.168.1.99:7125"},
        credentials={},
        enabled=True,
    )
    printer_gateway.upsert_connection_spec(spec, db_url)

    class CommandErrorAdapter:
        def fetch_telemetry(self) -> Telemetry:
            raise PrinterCommandError("Moonraker rejected request (400)")

        def close(self) -> None:
            pass

    monkeypatch.setattr(printer_gateway, "build_adapter", lambda _s, **_kw: CommandErrorAdapter())
    assert printer_gateway.refresh_printer("p-cmd", db_url) is None

    with open_db(db_url) as db:
        row = db.execute(
            "SELECT relay_connected, status FROM printers WHERE id = 'p-cmd'"
        ).fetchone()
        assert row[0] == 0
        assert row[1] == "available"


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


@pytest.mark.parametrize("headers", [None, {"X-Api-Key": "camera-key"}])
def test_fetch_http_snapshot_strips_credentials_on_cross_origin_redirect(headers):
    seen_headers: list[dict[str, str]] = []

    def redirect_transport(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        if request.url.host == "cam.local":
            return httpx.Response(302, headers={"location": "http://evil.local/frame.jpg"})
        if request.url.host == "evil.local":
            return httpx.Response(200, content=b"\xff\xd8\xff\xd9", headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    frame = fetch_http_snapshot(
        "http://cam.local/snap.jpg",
        headers=headers,
        auth=httpx.BasicAuth("camera", "secret"),
        transport=httpx.MockTransport(redirect_transport),
    )
    assert frame is not None and frame.content == b"\xff\xd8\xff\xd9"
    assert seen_headers[0]["authorization"].startswith("Basic ")
    assert seen_headers[0].get("x-api-key") == ("camera-key" if headers else None)
    assert "authorization" not in seen_headers[1]
    assert "x-api-key" not in seen_headers[1]


def test_fetch_http_snapshot_keeps_headers_on_same_origin_redirect():
    seen_headers: list[dict[str, str]] = []

    def same_origin_transport(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        if request.url.path == "/snap.jpg":
            return httpx.Response(302, headers={"location": "/frame.jpg"})
        return httpx.Response(200, content=b"\xff\xd8\xff\xd9", headers={"content-type": "image/jpeg"})

    frame = fetch_http_snapshot(
        "http://cam.local/snap.jpg",
        headers={"X-Api-Key": "moon-secret"},
        auth=httpx.BasicAuth("camera", "secret"),
        transport=httpx.MockTransport(same_origin_transport),
    )
    assert frame is not None
    assert seen_headers[-1].get("x-api-key") == "moon-secret"
    assert seen_headers[-1]["authorization"] == seen_headers[0]["authorization"]


def test_refresh_printer_handles_adapter_construction_config_error(tmp_path, monkeypatch):
    db_url = f"file:{tmp_path / 'cfg_err.db'}"
    apply_drizzle_migrations(db_url)
    now = _utc_iso()
    with open_db(db_url) as db:
        seed_operator_defaults(db)
        db.execute(
            """INSERT INTO printers
                   (id, name, model_key, manufacturer, bed_x_mm, bed_y_mm, bed_z_mm,
                    status, relay_connected, updated_at)
               VALUES ('p-bad', 'Bad Printer', 'prusa-core-one+', 'Prusa', 250, 220, 270,
                       'available', 1, ?)""",
            (now,),
        )
        db.commit()
    spec = PrinterConnectionSpec(
        printer_id="p-bad",
        provider="klipper",
        transport="direct",
        config={"base_url": "http://192.168.1.99:7125"},
        credentials={},
        enabled=True,
    )
    printer_gateway.upsert_connection_spec(spec, db_url)

    def fail_build(_spec, **_kwargs):
        raise PrinterConfigError("bad persisted config")

    monkeypatch.setattr(printer_gateway, "_adapter_from_spec", fail_build)
    assert printer_gateway.refresh_printer("p-bad", db_url) is None
    with open_db(db_url) as db:
        row = db.execute(
            "SELECT relay_connected, status FROM printers WHERE id = 'p-bad'"
        ).fetchone()
        assert row[0] == 0
        assert row[1] == "available"


def test_validate_camera_url_rejects_invalid_port_and_whitespace():
    from backend.printers.base import validate_camera_url

    assert validate_camera_url("rtsp://user:pw@cam.local:8554/stream") == "rtsp://user:pw@cam.local:8554/stream"
    with pytest.raises(PrinterConfigError):
        validate_camera_url("rtsp://user:pw@cam.local:99999/stream")
    with pytest.raises(PrinterConfigError):
        validate_camera_url("rtsp://user:pw@cam.local:abc/stream")
    with pytest.raises(PrinterConfigError):
        validate_camera_url("http://cam.local/ snap.jpg")
    with pytest.raises(PrinterConfigError):
        validate_camera_url("ftp://cam.local/stream")


def test_redact_url_credentials_survives_invalid_port_without_crash():
    from backend.printers.base import redact_url_credentials

    # redact_url_credentials accesses parsed.port; invalid ports must not crash it.
    assert redact_url_credentials("rtsp://user:pw@cam.local:99999/s") == "rtsp://user:***@cam.local:99999/s"


def test_validate_urls_block_metadata_ips_and_allow_lan():
    from backend.printers.base import validate_camera_url

    assert validate_http_url("http://192.168.1.50:7125", "Klipper base_url")
    assert validate_http_url("http://127.0.0.1:7125", "Klipper base_url")
    assert validate_camera_url("http://10.0.0.5/snap.jpg")

    for blocked in (
        "http://169.254.169.254/latest/meta-data/",
        "http://169.254.170.2/v2/credentials",
        "http://[fe80::1]/snap",
        "http://[fd00:ec2::254]/latest/meta-data/",
        "http://100.100.100.200/latest/meta-data/",
    ):
        with pytest.raises(PrinterConfigError):
            validate_http_url(blocked, "test")
        with pytest.raises(PrinterConfigError):
            validate_camera_url(blocked)


def test_fetch_http_snapshot_blocks_redirect_to_metadata_ip():
    def redirect_to_metadata(request: httpx.Request) -> httpx.Response:
        if request.url.host == "cam.local":
            return httpx.Response(
                302, headers={"location": "http://169.254.169.254/latest/meta-data/"}
            )
        pytest.fail("Should never follow redirect to metadata IP")

    with pytest.raises(PrinterUnavailableError):
        fetch_http_snapshot(
            "http://cam.local/snap.jpg",
            transport=httpx.MockTransport(redirect_to_metadata),
        )
