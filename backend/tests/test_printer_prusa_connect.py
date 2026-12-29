"""Unit tests for the Prusa Connect cloud printer adapter."""

from __future__ import annotations

import base64
from urllib.parse import parse_qs

import httpx
import pytest

from backend.printers.base import (
    PrinterAuthError,
    PrinterCommandError,
    PrinterConfigError,
    PrinterConnectionSpec,
    PrinterUnavailableError,
)
from backend.printers.prusa_connect import PrusaConnectAdapter


def _oauth_spec(**config_overrides: object) -> PrinterConnectionSpec:
    config: dict[str, object] = {
        "connect_printer_id": "prusa-mk4-01",
        "base_url": "https://connect.example.test",
        **config_overrides,
    }
    return PrinterConnectionSpec(
        printer_id="printer-1",
        provider="prusa_connect",
        config=config,
        credentials={"client_id": "cid-123", "client_secret": "csec-456"},
    )


def _bearer_spec(**config_overrides: object) -> PrinterConnectionSpec:
    config: dict[str, object] = {
        "connect_printer_id": "prusa-mk4-01",
        "base_url": "https://connect.example.test",
        **config_overrides,
    }
    return PrinterConnectionSpec(
        printer_id="printer-1",
        provider="prusa_connect",
        config=config,
        credentials={"access_token": "static-bearer-token"},
    )


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_oauth2_token_fetch_caching_and_expiry_refresh() -> None:
    clock = FakeClock(1000.0)
    token_calls = 0
    api_auth_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        if request.url.path == "/oauth/token":
            token_calls += 1
            body = parse_qs(request.content.decode())
            assert body == {"grant_type": ["client_credentials"]}
            assert request.headers["Authorization"].startswith("Basic ")
            return httpx.Response(
                200,
                json={"access_token": f"tok-{token_calls}", "expires_in": 120},
            )
        if request.url.path == "/api/v2/printers/prusa-mk4-01":
            api_auth_headers.append(request.headers.get("Authorization"))
            return httpx.Response(200, json={"state": "READY"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    adapter = PrusaConnectAdapter(
        connect_printer_id="prusa-mk4-01",
        auth_type="oauth2",
        base_url="https://connect.example.test",
        client_id="cid-123",
        client_secret="csec-456",
        transport=httpx.MockTransport(handler),
        clock=clock,
    )

    with adapter:
        adapter.fetch_telemetry()
        # Still before expiry - 30s (1000 + 120 - 30 = 1090): uses cached token.
        clock.now = 1089.0
        adapter.fetch_telemetry()
        assert token_calls == 1

        # At expiry - 30s (1090.0): refreshes token.
        clock.now = 1090.0
        adapter.fetch_telemetry()
        assert token_calls == 2

    assert api_auth_headers == [
        "Bearer tok-1",
        "Bearer tok-1",
        "Bearer tok-2",
    ]


def test_oauth2_retries_once_on_401_then_succeeds() -> None:
    token_calls = 0
    api_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls, api_calls
        if request.url.path == "/oauth/token":
            token_calls += 1
            return httpx.Response(
                200,
                json={"access_token": f"tok-{token_calls}", "expires_in": 3600},
            )
        api_calls += 1
        if api_calls == 1:
            assert request.headers["Authorization"] == "Bearer tok-1"
            return httpx.Response(401, json={"error": "expired"})
        assert request.headers["Authorization"] == "Bearer tok-2"
        return httpx.Response(200, json={"state": "IDLE"})

    adapter = PrusaConnectAdapter.from_spec(
        _oauth_spec(),
        transport=httpx.MockTransport(handler),
    )
    with adapter:
        telemetry = adapter.fetch_telemetry()

    assert telemetry.state == "available"
    assert token_calls == 2
    assert api_calls == 2


def test_oauth2_retry_still_401_or_403_raises_auth_error() -> None:
    token_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        if request.url.path == "/oauth/token":
            token_calls += 1
            return httpx.Response(200, json={"access_token": f"tok-{token_calls}"})
        return httpx.Response(401, json={"error": "invalid"})

    adapter = PrusaConnectAdapter.from_spec(
        _oauth_spec(),
        transport=httpx.MockTransport(handler),
    )
    with adapter, pytest.raises(PrinterAuthError):
        adapter.fetch_telemetry()
    assert token_calls == 2


def test_oauth2_token_endpoint_failures() -> None:
    def auth_fail(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "bad_client"})

    with (
        PrusaConnectAdapter.from_spec(_oauth_spec(), transport=httpx.MockTransport(auth_fail)) as a,
        pytest.raises(PrinterAuthError),
    ):
        a.fetch_telemetry()

    def missing_token(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"token_type": "bearer"})

    with (
        PrusaConnectAdapter.from_spec(
            _oauth_spec(), transport=httpx.MockTransport(missing_token)
        ) as a,
        pytest.raises(PrinterAuthError),
    ):
        a.fetch_telemetry()

    def transport_fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("dns failed", request=request)

    with (
        PrusaConnectAdapter.from_spec(
            _oauth_spec(), transport=httpx.MockTransport(transport_fail)
        ) as a,
        pytest.raises(PrinterUnavailableError),
    ):
        a.fetch_telemetry()


def test_bearer_mode_auto_inferred_and_no_retry_on_401() -> None:
    seen_auth: list[str | None] = []
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        seen_auth.append(request.headers.get("Authorization"))
        if calls == 1:
            return httpx.Response(200, json={"state": "OPERATIONAL"})
        return httpx.Response(401, json={"error": "unauthorized"})

    adapter = PrusaConnectAdapter.from_spec(
        _bearer_spec(),
        transport=httpx.MockTransport(handler),
    )
    with adapter:
        telemetry = adapter.fetch_telemetry()
        assert telemetry.state == "available"
        with pytest.raises(PrinterAuthError):
            adapter.fetch_telemetry()

    assert seen_auth == ["Bearer static-bearer-token", "Bearer static-bearer-token"]
    assert calls == 2


def test_fetch_telemetry_nested_and_flat_formats() -> None:
    payloads = [
        {
            "state": "PRINTING",
            "telemetry": {
                "temperatures": {"nozzle": 215.4, "bed": 60.0},
                "target_nozzle": 215,
                "target_bed": 60,
            },
            "job": {
                "progress": 42.567,
                "time_remaining": 1800,
                "time_printing": 900,
                "file": {"name": "benchy.gcode"},
            },
        },
        {
            "state": "PAUSED",
            "temp_nozzle": 0.0,
            "temp_bed": 55.2,
            "target_nozzle": 0.0,
            "target_bed": 60.0,
            "job": {
                "progress": 105.0,
                "time_remaining": 120,
                "time_printing": 600,
                "path": "/usb/bracket.bgcode",
            },
        },
        {
            "state": "BUSY",
            "telemetry": {"temp_nozzle": 190.0, "temp_bed": 50.0},
        },
    ]
    idx = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal idx
        body = payloads[idx]
        idx += 1
        return httpx.Response(200, json=body)

    adapter = PrusaConnectAdapter.from_spec(
        _bearer_spec(),
        transport=httpx.MockTransport(handler),
    )
    with adapter:
        t1 = adapter.fetch_telemetry()
        assert t1.state == "printing"
        assert t1.nozzle_c == 215.4
        assert t1.bed_c == 60.0
        assert t1.nozzle_target_c == 215.0
        assert t1.bed_target_c == 60.0
        assert t1.progress_pct == 42.57
        assert t1.time_remaining_s == 1800.0
        assert t1.time_elapsed_s == 900.0
        assert t1.current_file == "benchy.gcode"

        t2 = adapter.fetch_telemetry()
        assert t2.state == "held"
        assert t2.nozzle_c == 0.0
        assert t2.bed_c == 55.2
        assert t2.nozzle_target_c == 0.0
        assert t2.bed_target_c == 60.0
        assert t2.progress_pct == 100.0
        assert t2.current_file == "/usb/bracket.bgcode"

        t3 = adapter.fetch_telemetry()
        assert t3.state == "held"
        assert t3.nozzle_c == 190.0
        assert t3.bed_c == 50.0


@pytest.mark.parametrize(
    ("raw_state", "expected"),
    [
        ("READY", "available"),
        ("idle", "available"),
        ("OPERATIONAL", "available"),
        ("STOPPED", "available"),
        ("PRINTING", "printing"),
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
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"state": raw_state})

    adapter = PrusaConnectAdapter.from_spec(
        _bearer_spec(),
        transport=httpx.MockTransport(handler),
    )
    with adapter:
        assert adapter.fetch_telemetry().state == expected


def test_upload_gcode_with_and_without_start() -> None:
    recorded: list[tuple[str, str, str | None, str | None, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append(
            (
                request.method,
                request.url.path,
                request.headers.get("Content-Type"),
                request.headers.get("Print-After-Upload"),
                request.content,
            )
        )
        return httpx.Response(201, json={"ok": True})

    adapter = PrusaConnectAdapter.from_spec(
        _bearer_spec(),
        transport=httpx.MockTransport(handler),
    )
    with adapter:
        res1 = adapter.upload_gcode("folder/part.gcode", b"G28\n", start_print=False)
        res2 = adapter.upload_gcode("part2.gcode", b"G29\n", start_print=True)
        with pytest.raises(PrinterCommandError):
            adapter.upload_gcode("../evil.gcode", b"G28\n")

    assert res1.remote_path == "part.gcode"
    assert res1.started is False
    assert res1.raw == {"ok": True}
    assert res2.remote_path == "part2.gcode"
    assert res2.started is True

    assert recorded[0] == (
        "PUT",
        "/api/v2/printers/prusa-mk4-01/files/part.gcode",
        "application/octet-stream",
        "?0",
        b"G28\n",
    )
    assert recorded[1] == (
        "PUT",
        "/api/v2/printers/prusa-mk4-01/files/part2.gcode",
        "application/octet-stream",
        "?1",
        b"G29\n",
    )


def test_send_commands_and_hold_offline_noop() -> None:
    requests_seen: list[tuple[str, str, bytes, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(
            (
                request.method,
                request.url.path,
                request.content,
                request.headers.get("Print-After-Upload"),
            )
        )
        if request.url.path.endswith("/job") and b'"pause"' in request.content:
            return httpx.Response(404, json={"detail": "no active job"})
        if request.url.path.endswith("/job") and b'"cancel"' in request.content:
            return httpx.Response(409, json={"detail": "conflict"})
        return httpx.Response(204)

    adapter = PrusaConnectAdapter.from_spec(
        _bearer_spec(),
        transport=httpx.MockTransport(handler),
    )
    with adapter:
        # start with bytes gcode
        adapter.send_command("start", {"filename": "a.gcode", "gcode": b"G28\n"})
        # start with base64 gcode
        encoded = base64.b64encode(b"M104 S200\n").decode("ascii")
        adapter.send_command("dispatch", {"filename": "b.gcode", "gcode": encoded})
        # start with existing remote file
        adapter.send_command("start_next", {"remote_path": "c.gcode"})
        # resume
        adapter.send_command("resume")
        # hold / offline tolerate 404/409
        adapter.send_command("hold")
        adapter.send_command("offline")
        # pause / cancel still fail on 404/409
        with pytest.raises(PrinterCommandError):
            adapter.send_command("pause")
        with pytest.raises(PrinterCommandError):
            adapter.send_command("cancel")
        # start missing payload
        with pytest.raises(PrinterCommandError):
            adapter.send_command("start", {})

    assert requests_seen[0][0:2] == ("PUT", "/api/v2/printers/prusa-mk4-01/files/a.gcode")
    assert requests_seen[0][3] == "?1"
    assert requests_seen[1][0:2] == ("PUT", "/api/v2/printers/prusa-mk4-01/files/b.gcode")
    assert requests_seen[1][2] == b"M104 S200\n"
    assert requests_seen[1][3] == "?1"
    assert requests_seen[2][0:2] == ("POST", "/api/v2/printers/prusa-mk4-01/job")
    assert b'"start"' in requests_seen[2][2] and b'"c.gcode"' in requests_seen[2][2]
    assert b'"resume"' in requests_seen[3][2]
    assert b'"pause"' in requests_seen[4][2]
    assert b'"cancel"' in requests_seen[5][2]


def test_http_error_mapping() -> None:
    for status, exc_type in [
        (403, PrinterAuthError),
        (500, PrinterUnavailableError),
        (503, PrinterUnavailableError),
        (400, PrinterCommandError),
        (422, PrinterCommandError),
    ]:
        def handler(_: httpx.Request, code: int = status) -> httpx.Response:
            return httpx.Response(code, text="boom")

        with (
            PrusaConnectAdapter.from_spec(
                _bearer_spec(), transport=httpx.MockTransport(handler)
            ) as adapter,
            pytest.raises(exc_type),
        ):
            adapter.fetch_telemetry()

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    with (
        PrusaConnectAdapter.from_spec(
            _bearer_spec(), transport=httpx.MockTransport(timeout_handler)
        ) as adapter,
        pytest.raises(PrinterUnavailableError),
    ):
        adapter.fetch_telemetry()


def test_config_validation_errors() -> None:
    # Missing connect_printer_id
    with pytest.raises(PrinterConfigError):
        PrusaConnectAdapter.from_spec(
            PrinterConnectionSpec(
                printer_id="p1",
                provider="prusa_connect",
                config={},
                credentials={"access_token": "tok"},
            )
        )

    # Unsupported auth_type
    with pytest.raises(PrinterConfigError):
        PrusaConnectAdapter.from_spec(_bearer_spec(auth_type="digest"))

    # Missing oauth2 credentials
    with pytest.raises(PrinterConfigError):
        PrusaConnectAdapter.from_spec(
            PrinterConnectionSpec(
                printer_id="p1",
                provider="prusa_connect",
                config={"connect_printer_id": "mk4"},
                credentials={"client_id": "only-id"},
            )
        )

    # Missing bearer token when auth_type="bearer"
    with pytest.raises(PrinterConfigError):
        PrusaConnectAdapter.from_spec(
            PrinterConnectionSpec(
                printer_id="p1",
                provider="prusa_connect",
                config={"connect_printer_id": "mk4", "auth_type": "bearer"},
                credentials={},
            )
        )

    # Invalid timeout_s
    with pytest.raises(PrinterConfigError):
        PrusaConnectAdapter.from_spec(_bearer_spec(timeout_s=-1))


def test_prusa_connect_camera_snapshot_and_json_redirect() -> None:
    def direct_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/printers/prusa-mk4-01/camera/snap":
            return httpx.Response(200, content=b"\xff\xd8\xff\xe0PNG", headers={"content-type": "image/png"})
        return httpx.Response(404)

    with PrusaConnectAdapter.from_spec(
        _bearer_spec(), transport=httpx.MockTransport(direct_handler)
    ) as a:
        frame = a.fetch_camera_snapshot()
        assert frame is not None
        assert frame.content_type == "image/png"

    def json_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/printers/prusa-mk4-01/camera/snap":
            return httpx.Response(200, json={"snapshot_url": "https://cdn.example/snap.jpg"})
        if str(request.url) == "https://cdn.example/snap.jpg":
            return httpx.Response(200, content=b"\xff\xd8\xff\xe0CDN", headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    with PrusaConnectAdapter.from_spec(
        _bearer_spec(), transport=httpx.MockTransport(json_handler)
    ) as a:
        frame = a.fetch_camera_snapshot()
        assert frame is not None
        assert frame.content == b"\xff\xd8\xff\xe0CDN"

    def none_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(204)

    with PrusaConnectAdapter.from_spec(
        _bearer_spec(), transport=httpx.MockTransport(none_handler)
    ) as a:
        assert a.fetch_camera_snapshot() is None


def test_prusa_connect_rejects_foreign_origin_token_url() -> None:
    with pytest.raises(PrinterConfigError):
        PrusaConnectAdapter.from_spec(
            _oauth_spec(token_url="https://evil.example/oauth/token")
        )
    with pytest.raises(PrinterConfigError):
        PrusaConnectAdapter.from_spec(
            _oauth_spec(token_url="//evil.example/oauth/token")
        )
    # Same-origin absolute token_url is allowed.
    with PrusaConnectAdapter.from_spec(
        _oauth_spec(token_url="https://connect.example.test/oauth/token")
    ):
        pass
