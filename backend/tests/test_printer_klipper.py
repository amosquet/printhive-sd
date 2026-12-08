"""Unit tests for the Klipper (Moonraker) printer adapter."""

from __future__ import annotations

import base64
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
from backend.printers.klipper import KlipperAdapter


def _make_spec(
    *,
    config: dict[str, Any] | None = None,
    credentials: dict[str, Any] | None = None,
) -> PrinterConnectionSpec:
    return PrinterConnectionSpec(
        printer_id="printer-klipper-1",
        provider="klipper",
        config=config if config is not None else {"base_url": "http://voron.local:7125"},
        credentials=credentials if credentials is not None else {},
    )


def test_auth_none_trusted_lan() -> None:
    captured_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(dict(request.headers))
        return httpx.Response(200, json={"result": {"status": {"webhooks": {"state": "ready"}, "print_stats": {"state": "standby"}}}})

    adapter = KlipperAdapter.from_spec(
        _make_spec(config={"base_url": "http://voron.local:7125/"}),
        transport=httpx.MockTransport(handler),
    )
    with adapter:
        telemetry = adapter.fetch_telemetry()

    assert telemetry.state == "available"
    assert "x-api-key" not in captured_headers
    assert "authorization" not in captured_headers


def test_auth_api_key_header() -> None:
    captured_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(dict(request.headers))
        return httpx.Response(200, json={"result": {"status": {"print_stats": {"state": "standby"}}}})

    adapter = KlipperAdapter.from_spec(
        _make_spec(
            config={"base_url": "http://voron.local:7125", "auth_type": "api_key"},
            credentials={"api_key": "secret-moonraker-key"},
        ),
        transport=httpx.MockTransport(handler),
    )
    with adapter:
        adapter.fetch_telemetry()

    assert captured_headers.get("x-api-key") == "secret-moonraker-key"


def test_auth_bearer_header() -> None:
    captured_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(dict(request.headers))
        return httpx.Response(200, json={"result": {"status": {"print_stats": {"state": "standby"}}}})

    adapter = KlipperAdapter.from_spec(
        _make_spec(
            config={"base_url": "http://voron.local:7125", "auth_type": "bearer"},
            credentials={"access_token": "jwt-token-123"},
        ),
        transport=httpx.MockTransport(handler),
    )
    with adapter:
        adapter.fetch_telemetry()

    assert captured_headers.get("authorization") == "Bearer jwt-token-123"


@pytest.mark.parametrize(
    ("config", "credentials"),
    [
        ({}, {}),
        ({"base_url": "http://voron.local:7125", "auth_type": "api_key"}, {}),
        ({"base_url": "http://voron.local:7125", "auth_type": "bearer"}, {}),
        ({"base_url": "http://voron.local:7125", "auth_type": "basic"}, {}),
        ({"base_url": "http://voron.local:7125", "timeout_s": -1}, {}),
    ],
)
def test_config_errors(config: dict[str, Any], credentials: dict[str, Any]) -> None:
    with pytest.raises(PrinterConfigError):
        KlipperAdapter.from_spec(_make_spec(config=config, credentials=credentials))


def test_telemetry_printing_progress_and_remaining_time() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/printer/objects/query"
        assert "print_stats" in str(request.url)
        return httpx.Response(
            200,
            json={
                "result": {
                    "status": {
                        "webhooks": {"state": "ready"},
                        "print_stats": {
                            "state": "printing",
                            "filename": "benchy.gcode",
                            "print_duration": 300.0,
                        },
                        "extruder": {"temperature": 215.4, "target": 215.0},
                        "heater_bed": {"temperature": 60.1, "target": 60.0},
                        "virtual_sdcard": {"progress": 0.25},
                        "display_status": {"progress": 0.20},
                    }
                }
            },
        )

    adapter = KlipperAdapter.from_spec(_make_spec(), transport=httpx.MockTransport(handler))
    with adapter:
        t = adapter.fetch_telemetry()

    assert t.state == "printing"
    assert t.progress_pct == 25.0
    assert t.nozzle_c == 215.4
    assert t.nozzle_target_c == 215.0
    assert t.bed_c == 60.1
    assert t.bed_target_c == 60.0
    assert t.time_elapsed_s == 300.0
    assert t.time_remaining_s == 900.0
    assert t.current_file == "benchy.gcode"


def test_telemetry_fallback_display_status_and_states() -> None:
    payloads: list[dict[str, Any]] = [
        {
            "result": {
                "status": {
                    "webhooks": {"state": "shutdown"},
                    "print_stats": {"state": "printing"},
                }
            }
        },
        {
            "result": {
                "status": {
                    "webhooks": {"state": "startup"},
                    "print_stats": {"state": "standby"},
                }
            }
        },
        {
            "result": {
                "status": {
                    "webhooks": {"state": "ready"},
                    "print_stats": {"state": "complete", "filename": "part.gcode"},
                    "display_status": {"progress": 1.0},
                }
            }
        },
        {
            "result": {
                "status": {
                    "webhooks": {"state": "ready"},
                    "print_stats": {"state": "standby", "filename": ""},
                    "virtual_sdcard": {"progress": 0.5},
                }
            }
        },
        {
            "result": {
                "status": {
                    "webhooks": {"state": "ready"},
                    "print_stats": {"state": "paused", "filename": "part.gcode"},
                    "virtual_sdcard": {"progress": 0.4},
                }
            }
        },
    ]

    idx = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal idx
        body = payloads[idx]
        idx += 1
        return httpx.Response(200, json=body)

    adapter = KlipperAdapter.from_spec(_make_spec(), transport=httpx.MockTransport(handler))
    with adapter:
        assert adapter.fetch_telemetry().state == "error"
        assert adapter.fetch_telemetry().state == "offline"

        complete = adapter.fetch_telemetry()
        assert complete.state == "finished_needs_clearing"
        assert complete.progress_pct == 100.0

        idle = adapter.fetch_telemetry()
        assert idle.state == "available"
        assert idle.current_file is None
        assert idle.progress_pct is None

        paused = adapter.fetch_telemetry()
        assert paused.state == "held"
        assert paused.progress_pct == 40.0


def test_upload_gcode_with_and_without_upload_path() -> None:
    requests: list[tuple[str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.url.path, request.content))
        if b'name="path"' in request.content:
            return httpx.Response(201, json={"item": {"path": "printhive/cube.gcode"}})
        return httpx.Response(201, json={})

    adapter_with_path = KlipperAdapter.from_spec(
        _make_spec(config={"base_url": "http://voron.local:7125", "upload_path": "/printhive/"}),
        transport=httpx.MockTransport(handler),
    )
    with adapter_with_path:
        res1 = adapter_with_path.upload_gcode("cube.gcode", b"G28\n", start_print=True)

    assert res1.remote_path == "printhive/cube.gcode"
    assert res1.started is True
    assert requests[0][0] == "/server/files/upload"
    assert b'name="root"\r\n\r\ngcodes' in requests[0][1]
    assert b'name="print"\r\n\r\ntrue' in requests[0][1]
    assert b'name="path"\r\n\r\nprinthive' in requests[0][1]

    adapter_no_path = KlipperAdapter.from_spec(
        _make_spec(),
        transport=httpx.MockTransport(handler),
    )
    with adapter_no_path:
        res2 = adapter_no_path.upload_gcode("cube.gcode", b"G28\n", start_print=False)

    assert res2.remote_path == "cube.gcode"
    assert res2.started is False
    assert b'name="print"\r\n\r\nfalse' in requests[1][1]
    assert b'name="path"' not in requests[1][1]


def test_upload_gcode_rejects_path_traversal() -> None:
    adapter = KlipperAdapter.from_spec(
        _make_spec(),
        transport=httpx.MockTransport(lambda _req: httpx.Response(200)),
    )
    with adapter, pytest.raises(PrinterCommandError):
        adapter.upload_gcode("../etc/passwd", b"G28\n")


def test_send_commands() -> None:
    calls: list[tuple[str, str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, dict(request.url.params)))
        if request.url.path == "/server/files/upload":
            return httpx.Response(201, json={"item": {"path": "job.gcode"}})
        return httpx.Response(200, json={"result": "ok"})

    adapter = KlipperAdapter.from_spec(_make_spec(), transport=httpx.MockTransport(handler))
    with adapter:
        adapter.send_command("start", {"filename": "benchy.gcode"})
        adapter.send_command("pause")
        adapter.send_command("resume")
        adapter.send_command("cancel")
        adapter.send_command("offline", {"emergency_stop": True})
        adapter.send_command("offline")
        encoded = base64.b64encode(b"G28\nG1 X10\n").decode("ascii")
        adapter.send_command("dispatch", {"filename": "job.gcode", "gcode": encoded})

    assert calls == [
        ("POST", "/printer/print/start", {"filename": "benchy.gcode"}),
        ("POST", "/printer/print/pause", {}),
        ("POST", "/printer/print/resume", {}),
        ("POST", "/printer/print/cancel", {}),
        ("POST", "/printer/emergency_stop", {}),
        ("POST", "/printer/print/cancel", {}),
        ("POST", "/server/files/upload", {}),
    ]


def test_send_command_validation_errors() -> None:
    adapter = KlipperAdapter.from_spec(
        _make_spec(),
        transport=httpx.MockTransport(lambda _req: httpx.Response(200)),
    )
    with adapter:
        with pytest.raises(PrinterCommandError):
            adapter.send_command("start", {})
        with pytest.raises(PrinterCommandError):
            adapter.send_command("start", {"gcode": "not-valid-base64!", "filename": "a.gcode"})
        with pytest.raises(PrinterCommandError):
            adapter.send_command("fly_to_moon")


def test_http_and_transport_error_mapping() -> None:
    def auth_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="Unauthorized")

    def unavailable_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="Service Unavailable")

    def bad_req_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "bad"})

    def transport_err_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=req)

    with (
        KlipperAdapter.from_spec(_make_spec(), transport=httpx.MockTransport(auth_handler)) as a,
        pytest.raises(PrinterAuthError),
    ):
        a.fetch_telemetry()

    with (
        KlipperAdapter.from_spec(
            _make_spec(), transport=httpx.MockTransport(unavailable_handler)
        ) as a,
        pytest.raises(PrinterUnavailableError),
    ):
        a.fetch_telemetry()

    with (
        KlipperAdapter.from_spec(
            _make_spec(), transport=httpx.MockTransport(bad_req_handler)
        ) as a,
        pytest.raises(PrinterCommandError),
    ):
        a.send_command("pause")

    with (
        KlipperAdapter.from_spec(
            _make_spec(), transport=httpx.MockTransport(transport_err_handler)
        ) as a,
        pytest.raises(PrinterUnavailableError),
    ):
        a.fetch_telemetry()


def test_klipper_camera_snapshot_from_webcams_list_and_mjpeg() -> None:
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        if request.url.path == "/server/webcams/list":
            return httpx.Response(
                200,
                json={
                    "result": {
                        "webcams": [
                            {"name": "disabled", "enabled": False, "snapshot_url": "/no.jpg"},
                            {"name": "cam1", "enabled": True, "snapshot_url": "/webcam/?action=snapshot"},
                        ]
                    }
                },
            )
        if request.url.path == "/webcam/":
            return httpx.Response(200, content=b"\xff\xd8\xff\xe0KLIPPER", headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    spec = PrinterConnectionSpec(
        printer_id="klipper-1",
        provider="klipper",
        config={"base_url": "http://voron.local:7125", "auth_type": "api_key"},
        credentials={"api_key": "moon-key"},
    )
    with KlipperAdapter.from_spec(spec, transport=httpx.MockTransport(handler)) as a:
        frame = a.fetch_camera_snapshot()
        assert frame is not None
        assert frame.content == b"\xff\xd8\xff\xe0KLIPPER"
        assert seen_headers[-1].get("x-api-key") == "moon-key"

    def empty_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": {"webcams": []}})

    with KlipperAdapter.from_spec(_make_spec(), transport=httpx.MockTransport(empty_handler)) as a:
        assert a.fetch_camera_snapshot() is None


def test_klipper_rtsp_webcam_stream_url_uses_rtsp_capture(monkeypatch) -> None:
    """An rtsp:// webcam stream_url must go through fetch_camera_url (ffmpeg), not HTTP."""
    from backend.printers.base import CameraFrame

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/server/webcams/list":
            return httpx.Response(
                200,
                json={
                    "result": {
                        "webcams": [
                            {"name": "cam", "enabled": True, "stream_url": "rtsp://cam.local:8554/live"}
                        ]
                    }
                },
            )
        return httpx.Response(404)

    captured: list[str] = []

    def fake_fetch_camera_url(url, **kwargs):
        captured.append(url)
        return CameraFrame(content=b"\xff\xd8\xff\xd9", content_type="image/jpeg")

    monkeypatch.setattr("backend.printers.klipper.fetch_camera_url", fake_fetch_camera_url)
    spec = PrinterConnectionSpec(
        printer_id="klipper-rtsp",
        provider="klipper",
        config={"base_url": "http://voron.local:7125"},
        credentials={},
    )
    with KlipperAdapter.from_spec(spec, transport=httpx.MockTransport(handler)) as a:
        frame = a.fetch_camera_snapshot()
    assert frame is not None
    assert captured == ["rtsp://cam.local:8554/live"]


def test_klipper_webcam_http_downgrade_does_not_send_auth_headers() -> None:
    """An http:// webcam URL on an https:// printer must not receive X-Api-Key."""
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        if request.url.path == "/server/webcams/list":
            return httpx.Response(
                200,
                json={
                    "result": {
                        "webcams": [
                            {"name": "cam", "enabled": True, "snapshot_url": "http://voron.local:7125/webcam/"}
                        ]
                    }
                },
            )
        return httpx.Response(200, content=b"\xff\xd8\xff\xd9", headers={"content-type": "image/jpeg"})

    spec = PrinterConnectionSpec(
        printer_id="klipper-https",
        provider="klipper",
        config={"base_url": "https://voron.local:7125", "auth_type": "api_key"},
        credentials={"api_key": "moon-secret"},
    )
    with KlipperAdapter.from_spec(spec, transport=httpx.MockTransport(handler)) as a:
        frame = a.fetch_camera_snapshot()
    assert frame is not None
    assert seen_headers[-1].get("x-api-key") is None
