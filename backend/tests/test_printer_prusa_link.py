"""Unit tests for the PrusaLink v1 printer adapter."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest

from backend.printers.base import (
    PrinterAuthError,
    PrinterCommandError,
    PrinterConfigError,
    PrinterConnectionSpec,
    PrinterUnavailableError,
)
from backend.printers.prusa_link import PrusaLinkAdapter


def _make_spec(
    *,
    config: dict[str, Any] | None = None,
    credentials: dict[str, Any] | None = None,
) -> PrinterConnectionSpec:
    return PrinterConnectionSpec(
        printer_id="prusa-1",
        provider="prusa_link",
        transport="direct",
        config={"base_url": "http://prusa.local", **(config or {})},
        credentials=(
            {"api_key": "secret-key"} if credentials is None else credentials
        ),
    )


def test_api_key_auth_header_sent() -> None:
    seen_headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers)
        return httpx.Response(
            200,
            json={"printer": {"state": "IDLE", "temp_nozzle": 25.0, "temp_bed": 24.0}},
        )

    with PrusaLinkAdapter.from_spec(
        _make_spec(), transport=httpx.MockTransport(handler)
    ) as adapter:
        telemetry = adapter.fetch_telemetry()

    assert telemetry.state == "available"
    assert len(seen_headers) == 1
    assert seen_headers[0]["X-Api-Key"] == "secret-key"


def test_digest_auth_challenge_response() -> None:
    attempts = 0
    seen_auth_headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Digest "):
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        'Digest realm="Printer API", nonce="abc123", qop="auth"'
                    )
                },
            )
        seen_auth_headers.append(auth_header)
        return httpx.Response(
            200,
            json={"printer": {"state": "READY"}},
        )

    spec = _make_spec(
        config={"auth_type": "digest"},
        credentials={"password": "maker-password"},
    )
    with PrusaLinkAdapter.from_spec(
        spec, transport=httpx.MockTransport(handler)
    ) as adapter:
        telemetry = adapter.fetch_telemetry()

    assert attempts == 2
    assert telemetry.state == "available"
    assert len(seen_auth_headers) == 1
    assert 'username="maker"' in seen_auth_headers[0]


def test_password_auth_type_uses_digest_with_custom_username() -> None:
    seen_auth_headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Digest "):
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        'Digest realm="Printer API", nonce="xyz789", qop="auth"'
                    )
                },
            )
        seen_auth_headers.append(auth_header)
        return httpx.Response(200, json={"printer": {"state": "IDLE"}})

    spec = _make_spec(
        config={"auth_type": "password"},
        credentials={"username": "admin", "password": "pw"},
    )
    with PrusaLinkAdapter.from_spec(
        spec, transport=httpx.MockTransport(handler)
    ) as adapter:
        telemetry = adapter.fetch_telemetry()

    assert telemetry.state == "available"
    assert 'username="admin"' in seen_auth_headers[0]


def test_fetch_telemetry_flat_schema_and_204_job() -> None:
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.url.path == "/api/v1/status":
            return httpx.Response(
                200,
                json={
                    "printer": {
                        "state": "PRINTING",
                        "temp_nozzle": 215.4,
                        "target_nozzle": 215.0,
                        "temp_bed": 60.2,
                        "target_bed": 60.0,
                    },
                    "job": {
                        "id": 42,
                        "progress": 55.5,
                        "time_remaining": 1200,
                        "time_printing": 600,
                    },
                },
            )
        if request.url.path == "/api/v1/job":
            # 204 No Content must not trigger .json() parsing error.
            return httpx.Response(204)
        raise AssertionError(f"Unexpected path: {request.url.path}")

    with PrusaLinkAdapter.from_spec(
        _make_spec(), transport=httpx.MockTransport(handler)
    ) as adapter:
        telemetry = adapter.fetch_telemetry()

    assert requests == [("GET", "/api/v1/status"), ("GET", "/api/v1/job")]
    assert telemetry.state == "printing"
    assert telemetry.nozzle_c == 215.4
    assert telemetry.nozzle_target_c == 215.0
    assert telemetry.bed_c == 60.2
    assert telemetry.bed_target_c == 60.0
    assert telemetry.progress_pct == 55.5
    assert telemetry.time_remaining_s == 1200.0
    assert telemetry.time_elapsed_s == 600.0
    assert telemetry.current_file is None


def test_fetch_telemetry_nested_temps_and_job_enrichment() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/status":
            return httpx.Response(
                200,
                json={
                    "printer": {
                        "state": "PAUSED",
                        "temperature": {
                            "nozzle": {"actual": 190.0, "target": 0.0},
                            "bed": {"actual": 55.0, "target": 0.0},
                        },
                    },
                    "job": {"progress": 120.0},
                },
            )
        if request.url.path == "/api/v1/job":
            return httpx.Response(
                200,
                json={
                    "id": 7,
                    "progress": 42.0,
                    "time_remaining": 300,
                    "time_printing": 150,
                    "file": {"display_name": "benchy.bgcode", "name": "BENCHY~1.BGC"},
                },
            )
        raise AssertionError(f"Unexpected path: {request.url.path}")

    with PrusaLinkAdapter.from_spec(
        _make_spec(), transport=httpx.MockTransport(handler)
    ) as adapter:
        telemetry = adapter.fetch_telemetry()

    assert telemetry.state == "held"
    assert telemetry.nozzle_c == 190.0
    assert telemetry.nozzle_target_c == 0.0
    assert telemetry.bed_c == 55.0
    assert telemetry.bed_target_c == 0.0
    assert telemetry.progress_pct == 100.0
    assert telemetry.current_file == "benchy.bgcode"
    assert telemetry.time_remaining_s == 300.0
    assert telemetry.time_elapsed_s == 150.0


@pytest.mark.parametrize(
    ("raw_state", "expected"),
    [
        ("IDLE", "available"),
        ("ready", "available"),
        ("OPERATIONAL", "available"),
        ("STOPPED", "available"),
        ("printing", "printing"),
        ("PAUSED", "held"),
        ("BUSY", "held"),
        ("ATTENTION", "held"),
        ("FINISHED", "finished_needs_clearing"),
        ("ERROR", "error"),
        ("OFFLINE", "offline"),
        ("UNKNOWN_STATE", "offline"),
    ],
)
def test_state_mappings(raw_state: str, expected: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/status":
            return httpx.Response(200, json={"printer": {"state": raw_state}})
        return httpx.Response(204)

    with PrusaLinkAdapter.from_spec(
        _make_spec(), transport=httpx.MockTransport(handler)
    ) as adapter:
        telemetry = adapter.fetch_telemetry()

    assert telemetry.state == expected


@pytest.mark.parametrize("start_print", [False, True])
def test_upload_gcode_headers_and_result(start_print: bool) -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["headers"] = dict(request.headers)
        captured["body"] = request.content
        return httpx.Response(201, json={"file": "part.gcode"})

    with PrusaLinkAdapter.from_spec(
        _make_spec(config={"storage": "sdcard"}),
        transport=httpx.MockTransport(handler),
    ) as adapter:
        result = adapter.upload_gcode(
            "part.gcode", b"G28\nG1 X10\n", start_print=start_print
        )

    assert captured["method"] == "PUT"
    assert captured["path"] == "/api/v1/files/sdcard/part.gcode"
    assert captured["headers"]["content-type"] == "application/octet-stream"
    assert captured["headers"]["print-after-upload"] == ("?1" if start_print else "?0")
    assert captured["headers"]["overwrite"] == "?1"
    assert captured["body"] == b"G28\nG1 X10\n"
    assert result.remote_path == "/sdcard/part.gcode"
    assert result.started is start_print
    assert result.raw == {"file": "part.gcode"}


def test_send_command_start_with_gcode_and_existing_file() -> None:
    calls: list[tuple[str, str, dict[str, str], bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            (request.method, request.url.path, dict(request.headers), request.content)
        )
        return httpx.Response(204)

    with PrusaLinkAdapter.from_spec(
        _make_spec(), transport=httpx.MockTransport(handler)
    ) as adapter:
        encoded = base64.b64encode(b"G28\n").decode("ascii")
        adapter.send_command("start", {"filename": "job.gcode", "gcode": encoded})
        adapter.send_command("dispatch", {"remote_path": "/usb/existing.gcode"})
        adapter.send_command("start", {"file": "another.bgcode"})

    assert calls[0][0] == "PUT"
    assert calls[0][1] == "/api/v1/files/usb/job.gcode"
    assert calls[0][2]["print-after-upload"] == "?1"
    assert calls[0][3] == b"G28\n"

    assert calls[1][0] == "POST"
    assert calls[1][1] == "/api/v1/files/usb/existing.gcode"

    assert calls[2][0] == "POST"
    assert calls[2][1] == "/api/v1/files/usb/another.bgcode"


def test_send_command_pause_resume_cancel_with_job_id() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/api/v1/job":
            return httpx.Response(200, json={"id": 99})
        return httpx.Response(204)

    with PrusaLinkAdapter.from_spec(
        _make_spec(), transport=httpx.MockTransport(handler)
    ) as adapter:
        adapter.send_command("pause")
        adapter.send_command("resume")
        adapter.send_command("cancel")

    assert calls == [
        ("GET", "/api/v1/job"),
        ("PUT", "/api/v1/job/99/pause"),
        ("GET", "/api/v1/job"),
        ("PUT", "/api/v1/job/99/resume"),
        ("GET", "/api/v1/job"),
        ("DELETE", "/api/v1/job/99"),
    ]


def test_send_command_hold_and_offline_noop_when_idle() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/v1/job":
            return httpx.Response(204)
        raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

    with PrusaLinkAdapter.from_spec(
        _make_spec(), transport=httpx.MockTransport(handler)
    ) as adapter:
        adapter.send_command("hold")
        adapter.send_command("offline")

        with pytest.raises(PrinterCommandError):
            adapter.send_command("pause")
        with pytest.raises(PrinterCommandError):
            adapter.send_command("resume")
        with pytest.raises(PrinterCommandError):
            adapter.send_command("cancel")


def test_path_double_prefix_guard() -> None:
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        return httpx.Response(200, json={"ok": True})

    with PrusaLinkAdapter.from_spec(
        _make_spec(), transport=httpx.MockTransport(handler)
    ) as adapter:
        adapter._request("GET", "/api/v1/status")
        adapter._request("GET", "/status")
        adapter._request("GET", "status")
        adapter._request("GET", "/api/v1")

    assert seen_paths == [
        "/api/v1/status",
        "/api/v1/status",
        "/api/v1/status",
        "/api/v1",
    ]


@pytest.mark.parametrize(
    ("status_code", "exc_type"),
    [
        (401, PrinterAuthError),
        (403, PrinterAuthError),
        (400, PrinterCommandError),
        (409, PrinterCommandError),
        (500, PrinterUnavailableError),
        (503, PrinterUnavailableError),
    ],
)
def test_http_error_mapping(status_code: int, exc_type: type[Exception]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, content=json.dumps({"error": "fail"}))

    with (
        PrusaLinkAdapter.from_spec(
            _make_spec(), transport=httpx.MockTransport(handler)
        ) as adapter,
        pytest.raises(exc_type),
    ):
        adapter.fetch_telemetry()


def test_transport_error_mapped_to_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    with (
        PrusaLinkAdapter.from_spec(
            _make_spec(), transport=httpx.MockTransport(handler)
        ) as adapter,
        pytest.raises(PrinterUnavailableError),
    ):
        adapter.fetch_telemetry()


@pytest.mark.parametrize(
    ("config", "credentials"),
    [
        ({}, {"api_key": "k"}),  # missing base_url
        ({"base_url": "http://prusa.local"}, {}),  # missing api_key
        (
            {"base_url": "http://prusa.local", "auth_type": "digest"},
            {},
        ),  # missing password
        (
            {"base_url": "http://prusa.local", "auth_type": "oauth"},
            {"api_key": "k"},
        ),  # unsupported auth_type
        (
            {"base_url": "http://prusa.local", "timeout_s": 0},
            {"api_key": "k"},
        ),  # invalid timeout
    ],
)
def test_config_errors(
    config: dict[str, Any], credentials: dict[str, Any]
) -> None:
    spec = PrinterConnectionSpec(
        printer_id="prusa-1",
        provider="prusa_link",
        config=config,
        credentials=credentials,
    )
    with pytest.raises(PrinterConfigError):
        PrusaLinkAdapter.from_spec(spec)


@pytest.mark.parametrize(
    "bad_filename",
    ["../evil.gcode", "dir/../evil.gcode", "..", "", "bad\x00name.gcode"],
)
def test_filename_traversal_rejection(bad_filename: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Should not make HTTP request for invalid filename")

    with (
        PrusaLinkAdapter.from_spec(
            _make_spec(), transport=httpx.MockTransport(handler)
        ) as adapter,
        pytest.raises(PrinterCommandError),
    ):
        adapter.upload_gcode(bad_filename, b"G28\n")


def test_prusa_link_camera_snapshot_and_override() -> None:
    def snap_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/cameras/snap":
            return httpx.Response(200, content=b"\xff\xd8\xff\xe0JPEG", headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    with PrusaLinkAdapter.from_spec(_make_spec(), transport=httpx.MockTransport(snap_handler)) as a:
        frame = a.fetch_camera_snapshot()
        assert frame is not None
        assert frame.content.startswith(b"\xff\xd8")
        assert frame.content_type == "image/jpeg"

    def missing_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    with PrusaLinkAdapter.from_spec(_make_spec(), transport=httpx.MockTransport(missing_handler)) as a:
        assert a.fetch_camera_snapshot() is None

    def mjpeg_handler(request: httpx.Request) -> httpx.Response:
        body = b"--frame\r\nContent-Type: image/jpeg\r\n\r\n\xff\xd8\xff\xe0CAM\xff\xd9\r\n--frame--\r\n"
        return httpx.Response(
            200,
            content=body,
            headers={"content-type": "multipart/x-mixed-replace; boundary=frame"},
        )

    spec_with_url = PrinterConnectionSpec(
        printer_id="prusa-1",
        provider="prusa_link",
        config={"base_url": "http://prusa.local", "camera_url": "http://esp32.local/stream.mjpg"},
        credentials={"api_key": "secret-key"},
    )
    with PrusaLinkAdapter.from_spec(spec_with_url, transport=httpx.MockTransport(mjpeg_handler)) as a:
        frame = a.fetch_camera_snapshot()
        assert frame is not None
        assert frame.content == b"\xff\xd8\xff\xe0CAM\xff\xd9"

    with pytest.raises(PrinterConfigError):
        PrusaLinkAdapter.from_spec(
            PrinterConnectionSpec(
                printer_id="prusa-1",
                provider="prusa_link",
                config={"base_url": "http://prusa.local", "camera_url": "file:///etc/passwd"},
                credentials={"api_key": "secret-key"},
            )
        )


def test_upload_and_start_paths_percent_encode_special_chars() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.raw_path.decode("ascii")))
        return httpx.Response(201, json={})

    with PrusaLinkAdapter.from_spec(
        _make_spec(config={"storage": "sdcard"}), transport=httpx.MockTransport(handler)
    ) as adapter:
        result = adapter.upload_gcode("part #1?.gcode", b"G28\n", start_print=False)
        adapter.send_command("start", {"remote_path": "/sdcard/my file #2.gcode"})

    assert calls[0] == ("PUT", "/api/v1/files/sdcard/part%20%231%3F.gcode")
    assert calls[1] == ("POST", "/api/v1/files/sdcard/my%20file%20%232.gcode")
    assert result.remote_path == "/sdcard/part #1?.gcode"
