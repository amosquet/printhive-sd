"""Unit tests for the Bambu Lab LAN (MQTT/TLS + Implicit FTPS) printer adapter."""

from __future__ import annotations

import base64
import ssl
from dataclasses import dataclass, field
from typing import Any, Self

import pytest

from backend.printers.bambu import (
    BambuAdapter,
    _build_ssl_context,
    _is_mqtt_auth_failure,
)
from backend.printers.base import (
    PrinterAuthError,
    PrinterCommandError,
    PrinterConfigError,
    PrinterConnectionSpec,
    PrinterUnavailableError,
)


@dataclass
class FakeMqttTransport:
    status_report: dict[str, Any] = field(default_factory=dict)
    status_error: Exception | None = None
    command_error: Exception | None = None
    status_calls: list[dict[str, Any]] = field(default_factory=list)
    published_commands: list[dict[str, Any]] = field(default_factory=list)

    def request_status(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        serial: str,
        tls_verify: bool,
        timeout_s: float,
    ) -> dict[str, Any]:
        self.status_calls.append(
            {
                "host": host,
                "port": port,
                "username": username,
                "password": password,
                "serial": serial,
                "tls_verify": tls_verify,
                "timeout_s": timeout_s,
            }
        )
        if self.status_error is not None:
            raise self.status_error
        return self.status_report

    def publish_command(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        serial: str,
        payload: dict[str, Any],
        tls_verify: bool,
        timeout_s: float,
    ) -> None:
        self.published_commands.append(
            {
                "host": host,
                "port": port,
                "username": username,
                "password": password,
                "serial": serial,
                "payload": payload,
                "tls_verify": tls_verify,
                "timeout_s": timeout_s,
            }
        )
        if self.command_error is not None:
            raise self.command_error


@dataclass
class FakeFtpsTransport:
    upload_error: Exception | None = None
    uploads: list[dict[str, Any]] = field(default_factory=list)

    def upload_file(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        remote_path: str,
        data: bytes,
        tls_verify: bool,
        timeout_s: float,
    ) -> None:
        self.uploads.append(
            {
                "host": host,
                "port": port,
                "username": username,
                "password": password,
                "remote_path": remote_path,
                "data": data,
                "tls_verify": tls_verify,
                "timeout_s": timeout_s,
            }
        )
        if self.upload_error is not None:
            raise self.upload_error


def _make_spec(
    *,
    config: dict[str, Any] | None = None,
    credentials: dict[str, Any] | None = None,
) -> PrinterConnectionSpec:
    return PrinterConnectionSpec(
        printer_id="printer-bambu-1",
        provider="bambu",
        config={"host": "192.168.1.50", "serial": "01S00A123456789"}
        if config is None
        else config,
        credentials={"access_code": "12345678"} if credentials is None else credentials,
    )


def _make_adapter(
    *,
    mqtt: FakeMqttTransport | None = None,
    ftps: FakeFtpsTransport | None = None,
    config: dict[str, Any] | None = None,
    credentials: dict[str, Any] | None = None,
) -> tuple[BambuAdapter, FakeMqttTransport, FakeFtpsTransport]:
    mqtt_fake = mqtt or FakeMqttTransport()
    ftps_fake = ftps or FakeFtpsTransport()
    adapter = BambuAdapter.from_spec(
        _make_spec(config=config, credentials=credentials),
        mqtt_transport=mqtt_fake,
        ftps_transport=ftps_fake,
    )
    return adapter, mqtt_fake, ftps_fake


@pytest.mark.parametrize(
    ("gcode_state", "expected_state"),
    [
        ("IDLE", "available"),
        ("idle", "available"),
        ("READY", "available"),
        ("PREPARE", "printing"),
        ("RUNNING", "printing"),
        ("PAUSE", "held"),
        ("FINISH", "finished_needs_clearing"),
        ("FAILED", "error"),
        ("OFFLINE", "offline"),
        ("UNKNOWN_STATE", "offline"),
        (None, "offline"),
    ],
)
def test_fetch_telemetry_state_mappings(
    gcode_state: str | None,
    expected_state: str,
) -> None:
    mqtt = FakeMqttTransport(
        status_report={
            "print": {
                "gcode_state": gcode_state,
                "mc_percent": 42.5,
                "nozzle_temper": 215.2,
                "nozzle_target_temper": 220.0,
                "bed_temper": 59.8,
                "bed_target_temper": 60.0,
                "mc_remaining_time": 12.5,
                "gcode_file": "/cache/benchy.gcode",
            }
        }
    )
    adapter, _, _ = _make_adapter(mqtt=mqtt)

    telemetry = adapter.fetch_telemetry()

    assert telemetry.state == expected_state
    assert telemetry.progress_pct == 42.5
    assert telemetry.nozzle_c == 215.2
    assert telemetry.nozzle_target_c == 220.0
    assert telemetry.bed_c == 59.8
    assert telemetry.bed_target_c == 60.0
    assert telemetry.time_remaining_s == 750.0
    assert telemetry.current_file == "/cache/benchy.gcode"
    assert mqtt.status_calls[0]["username"] == "bblp"
    assert mqtt.status_calls[0]["port"] == 8883


def test_fetch_telemetry_clamps_progress_and_subtask_fallback() -> None:
    mqtt = FakeMqttTransport(
        status_report={
            "print": {
                "gcode_state": "RUNNING",
                "mc_percent": 150,
                "mc_remaining_time": -1,
                "gcode_file": "",
                "subtask_name": "plate_1.3mf",
            }
        }
    )
    adapter, _, _ = _make_adapter(mqtt=mqtt)

    telemetry = adapter.fetch_telemetry()

    assert telemetry.progress_pct == 100.0
    assert telemetry.time_remaining_s is None
    assert telemetry.current_file == "plate_1.3mf"


def test_upload_gcode_without_start_print() -> None:
    adapter, mqtt, ftps = _make_adapter(
        config={
            "host": "192.168.1.50",
            "serial": "01S00A123456789",
            "upload_dir": "cache/",
        }
    )

    result = adapter.upload_gcode("benchy.gcode", b"G28\nG1 X10\n", start_print=False)

    assert result.remote_path == "/cache/benchy.gcode"
    assert result.started is False
    assert len(ftps.uploads) == 1
    assert ftps.uploads[0]["remote_path"] == "/cache/benchy.gcode"
    assert ftps.uploads[0]["port"] == 990
    assert ftps.uploads[0]["data"] == b"G28\nG1 X10\n"
    assert mqtt.published_commands == []


def test_upload_gcode_file_with_start_print() -> None:
    adapter, mqtt, ftps = _make_adapter()

    result = adapter.upload_gcode("cube.gcode", b"G28\n", start_print=True)

    assert result.remote_path == "/cache/cube.gcode"
    assert result.started is True
    assert len(ftps.uploads) == 1
    assert len(mqtt.published_commands) == 1
    assert mqtt.published_commands[0]["payload"] == {
        "print": {
            "command": "gcode_file",
            "param": "/cache/cube.gcode",
            "sequence_id": "0",
        }
    }


def test_upload_3mf_with_start_print_uses_project_file() -> None:
    adapter, mqtt, ftps = _make_adapter(
        config={
            "host": "192.168.1.50",
            "serial": "01S00A123456789",
            "use_ams": True,
            "bed_leveling": False,
        }
    )

    result = adapter.upload_gcode("benchy.gcode.3mf", b"PK\x03\x04", start_print=True)

    assert result.remote_path == "/cache/benchy.gcode.3mf"
    assert result.started is True
    assert len(ftps.uploads) == 1
    assert len(mqtt.published_commands) == 1
    assert mqtt.published_commands[0]["payload"] == {
        "print": {
            "command": "project_file",
            "param": "Metadata/plate_1.gcode",
            "url": "file:///sdcard/cache/benchy.gcode.3mf",
            "subtask_name": "benchy.gcode.3mf",
            "bed_leveling": False,
            "flow_cali": False,
            "vibration_cali": False,
            "layer_inspect": False,
            "use_ams": True,
            "sequence_id": "0",
        }
    }


def test_send_command_pause_resume_cancel() -> None:
    adapter, mqtt, _ = _make_adapter()

    adapter.send_command("pause")
    adapter.send_command("resume")
    adapter.send_command("cancel")

    assert [c["payload"] for c in mqtt.published_commands] == [
        {"print": {"command": "pause", "sequence_id": "0"}},
        {"print": {"command": "resume", "sequence_id": "0"}},
        {"print": {"command": "stop", "param": "", "sequence_id": "0"}},
    ]


def test_send_command_start_with_base64_gcode() -> None:
    adapter, mqtt, ftps = _make_adapter()
    encoded = base64.b64encode(b"G28\n").decode("ascii")

    adapter.send_command("start", {"filename": "part.gcode", "gcode": encoded})

    assert len(ftps.uploads) == 1
    assert ftps.uploads[0]["data"] == b"G28\n"
    assert mqtt.published_commands[0]["payload"]["print"]["command"] == "gcode_file"


def test_send_command_start_with_remote_path_and_file() -> None:
    adapter, mqtt, ftps = _make_adapter()

    adapter.send_command("start", {"remote_path": "/cache/model.3mf"})
    adapter.send_command("dispatch", {"file": "bracket.gcode"})

    assert ftps.uploads == []
    assert mqtt.published_commands[0]["payload"]["print"]["command"] == "project_file"
    assert (
        mqtt.published_commands[0]["payload"]["print"]["url"]
        == "file:///sdcard/cache/model.3mf"
    )
    assert mqtt.published_commands[1]["payload"]["print"]["command"] == "gcode_file"
    assert mqtt.published_commands[1]["payload"]["print"]["param"] == "/cache/bracket.gcode"


@pytest.mark.parametrize(
    ("config", "credentials"),
    [
        ({"serial": "01S00A"}, {"access_code": "12345678"}),
        ({"host": "192.168.1.50"}, {"access_code": "12345678"}),
        ({"host": "192.168.1.50", "serial": "01S00A"}, {}),
        (
            {"host": "192.168.1.50", "serial": "01S00A", "mqtt_port": 0},
            {"access_code": "12345678"},
        ),
        (
            {"host": "192.168.1.50", "serial": "01S00A", "timeout_s": -5},
            {"access_code": "12345678"},
        ),
    ],
)
def test_from_spec_missing_or_invalid_config_raises(
    config: dict[str, Any],
    credentials: dict[str, Any],
) -> None:
    with pytest.raises(PrinterConfigError):
        BambuAdapter.from_spec(_make_spec(config=config, credentials=credentials))


def test_from_spec_password_fallback_for_access_code() -> None:
    adapter, mqtt, _ = _make_adapter(credentials={"password": "fallback-code"})
    mqtt.status_report = {"print": {"gcode_state": "IDLE"}}

    telemetry = adapter.fetch_telemetry()
    assert telemetry.state == "available"
    assert mqtt.status_calls[0]["password"] == "fallback-code"


@pytest.mark.parametrize(
    "bad_filename",
    [
        "../secret.gcode",
        "dir/../secret.gcode",
        "..",
        "",
        "bad\x00name.gcode",
    ],
)
def test_upload_gcode_rejects_traversal_and_invalid_filenames(bad_filename: str) -> None:
    adapter, _, ftps = _make_adapter()

    with pytest.raises(PrinterCommandError):
        adapter.upload_gcode(bad_filename, b"G28\n")

    assert ftps.uploads == []


def test_error_propagation_from_transports() -> None:
    auth_mqtt = FakeMqttTransport(status_error=PrinterAuthError("bad access code"))
    adapter_auth, _, _ = _make_adapter(mqtt=auth_mqtt)
    with pytest.raises(PrinterAuthError):
        adapter_auth.fetch_telemetry()

    down_mqtt = FakeMqttTransport(status_error=PrinterUnavailableError("timeout"))
    adapter_down, _, _ = _make_adapter(mqtt=down_mqtt)
    with pytest.raises(PrinterUnavailableError):
        adapter_down.fetch_telemetry()

    auth_ftps = FakeFtpsTransport(upload_error=PrinterAuthError("530 Login incorrect"))
    adapter_ftps_auth, _, _ = _make_adapter(ftps=auth_ftps)
    with pytest.raises(PrinterAuthError):
        adapter_ftps_auth.upload_gcode("part.gcode", b"G28\n")

    down_ftps = FakeFtpsTransport(upload_error=PrinterUnavailableError("conn refused"))
    adapter_ftps_down, _, _ = _make_adapter(ftps=down_ftps)
    with pytest.raises(PrinterUnavailableError):
        adapter_ftps_down.upload_gcode("part.gcode", b"G28\n")


def test_send_command_invalid_inputs() -> None:
    adapter, _, _ = _make_adapter()

    with pytest.raises(PrinterCommandError):
        adapter.send_command("start", {})

    with pytest.raises(PrinterCommandError):
        adapter.send_command("start", {"filename": "a.gcode", "gcode": "not-valid-b64!"})

    with pytest.raises(PrinterCommandError):
        adapter.send_command("start", {"remote_path": "/cache/../evil.gcode"})

    with pytest.raises(PrinterCommandError):
        adapter.send_command("unknown_cmd")


def test_ssl_context_and_mqtt_auth_helpers() -> None:
    unverified = _build_ssl_context(False)
    assert unverified.verify_mode == ssl.CERT_NONE
    assert unverified.check_hostname is False

    verified = _build_ssl_context(True)
    assert verified.verify_mode == ssl.CERT_REQUIRED

    assert _is_mqtt_auth_failure(135) is True
    assert _is_mqtt_auth_failure("Not authorized") is True
    assert _is_mqtt_auth_failure(0) is False


def test_bambu_camera_snapshot_lan_jpeg_and_protocol_modes() -> None:
    from backend.printers.base import CameraFrame

    class FakeCameraTransport:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def capture_frame(self, **kwargs) -> CameraFrame | None:
            self.calls.append(kwargs)
            return CameraFrame(content=b"\xff\xd8\xff\xe0BAMBU", content_type="image/jpeg")

    fake_cam = FakeCameraTransport()
    spec = PrinterConnectionSpec(
        printer_id="bambu-1",
        provider="bambu",
        config={"host": "192.168.1.50", "serial": "01P00A0001"},
        credentials={"access_code": "12345678"},
    )
    with BambuAdapter.from_spec(spec, camera_transport=fake_cam) as adapter:
        frame = adapter.fetch_camera_snapshot()
        assert frame is not None
        assert frame.content == b"\xff\xd8\xff\xe0BAMBU"
        assert fake_cam.calls[0]["port"] == 6000

    none_spec = PrinterConnectionSpec(
        printer_id="bambu-2",
        provider="bambu",
        config={"host": "192.168.1.50", "serial": "01P00A0001", "camera_protocol": "none"},
        credentials={"access_code": "12345678"},
    )
    with BambuAdapter.from_spec(none_spec, camera_transport=fake_cam) as adapter:
        assert adapter.fetch_camera_snapshot() is None

    bad_proto = PrinterConnectionSpec(
        printer_id="bambu-3",
        provider="bambu",
        config={"host": "192.168.1.50", "serial": "01P00A0001", "camera_protocol": "bogus"},
        credentials={"access_code": "12345678"},
    )
    with pytest.raises(PrinterConfigError):
        BambuAdapter.from_spec(bad_proto)


def test_bambu_cloud_adapter_config_telemetry_commands_and_errors() -> None:
    from backend.printers.bambu import BambuCloudClient

    # Cloud mode defaults to region MQTT broker, tls_verify=True, u_ prefix, camera_protocol=none
    spec_us = PrinterConnectionSpec(
        printer_id="bambu-cloud-1",
        provider="bambu",
        config={"mode": "cloud", "region": "us", "serial": "01P00A0001"},
        credentials={"uid": "1234567", "access_token": "cloud-jwt-token"},
    )
    mqtt_fake = FakeMqttTransport(
        status_report={
            "print": {
                "gcode_state": "RUNNING",
                "mc_percent": 75,
                "nozzle_temper": 220.5,
                "bed_temper": 60.0,
                "mc_remaining_time": 10,
                "subtask_name": "benchy.3mf",
            }
        }
    )
    with BambuAdapter.from_spec(spec_us, mqtt_transport=mqtt_fake) as adapter:
        tel = adapter.fetch_telemetry()
        assert tel.state == "printing"
        assert tel.progress_pct == 75.0
        assert tel.time_remaining_s == 600.0
        assert tel.current_file == "benchy.3mf"
        assert mqtt_fake.status_calls[0]["host"] == "us.mqtt.bambulab.com"
        assert mqtt_fake.status_calls[0]["username"] == "u_1234567"
        assert mqtt_fake.status_calls[0]["password"] == "cloud-jwt-token"
        assert mqtt_fake.status_calls[0]["tls_verify"] is True

        # Start with hosted HTTPS file_url
        adapter.send_command(
            "start",
            {"file_url": "https://cdn.example/models/benchy.gcode.3mf"},
        )
        assert mqtt_fake.published_commands[-1]["payload"]["print"]["command"] == "project_file"
        assert (
            mqtt_fake.published_commands[-1]["payload"]["print"]["url"]
            == "https://cdn.example/models/benchy.gcode.3mf"
        )

        adapter.send_command("pause")
        assert mqtt_fake.published_commands[-1]["payload"]["print"]["command"] == "pause"

        # Direct FTPS upload rejected in cloud mode without ftps_host
        with pytest.raises(PrinterCommandError):
            adapter.upload_gcode("benchy.gcode", b"G28\n")

        # Default camera in cloud mode returns None
        assert adapter.fetch_camera_snapshot() is None

    # CN region + existing u_ prefix not doubled
    spec_cn = PrinterConnectionSpec(
        printer_id="bambu-cloud-cn",
        provider="bambu",
        config={"mode": "cloud", "region": "cn", "serial": "01P00A0002"},
        credentials={"uid": "u_999", "access_token": "tok"},
    )
    mqtt_cn = FakeMqttTransport()
    with BambuAdapter.from_spec(spec_cn, mqtt_transport=mqtt_cn) as adapter:
        adapter.fetch_telemetry()
        assert mqtt_cn.status_calls[0]["host"] == "cn.mqtt.bambulab.com"
        assert mqtt_cn.status_calls[0]["username"] == "u_999"

    # Missing uid / access_token / bad region
    with pytest.raises(PrinterConfigError):
        BambuAdapter.from_spec(
            PrinterConnectionSpec(
                printer_id="bad-1",
                provider="bambu",
                config={"mode": "cloud", "serial": "01P00A0001"},
                credentials={"access_token": "tok"},
            )
        )
    with pytest.raises(PrinterConfigError):
        BambuAdapter.from_spec(
            PrinterConnectionSpec(
                printer_id="bad-2",
                provider="bambu",
                config={"mode": "cloud", "serial": "01P00A0001"},
                credentials={"uid": "123"},
            )
        )
    with pytest.raises(PrinterConfigError):
        BambuAdapter.from_spec(
            PrinterConnectionSpec(
                printer_id="bad-3",
                provider="bambu",
                config={"mode": "cloud", "region": "eu", "serial": "01P00A0001"},
                credentials={"uid": "123", "access_token": "tok"},
            )
        )

    # BambuCloudClient REST login, 2FA verifyCode, get_uid, list_bind_devices
    import httpx

    def cloud_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/user-service/user/login":
            import json as _json

            body = _json.loads(request.content)
            if body.get("password") == "needs-2fa":
                return httpx.Response(200, json={"loginType": "verifyCode", "accessToken": ""})
            if body.get("code") == "123456" or body.get("password") == "ok":
                return httpx.Response(200, json={"accessToken": "cloud-tok-1"})
            return httpx.Response(401, json={"error": "bad creds"})
        if request.url.path == "/v1/user-service/user/sendemail/code":
            return httpx.Response(200, json={"success": True})
        if request.url.path == "/v1/design-user-service/my/preference":
            return httpx.Response(200, json={"uid": 888888})
        if request.url.path == "/v1/iot-service/api/user/bind":
            return httpx.Response(
                200,
                json={
                    "devices": [
                        {
                            "dev_id": "01P00A0001",
                            "name": "HIVE X1C",
                            "dev_model_name": "X1 Carbon",
                            "online": True,
                            "print_status": "IDLE",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    with BambuCloudClient(transport=httpx.MockTransport(cloud_handler)) as cloud:
        tfa = cloud.login("user@example.com", "needs-2fa")
        assert tfa["status"] == "verification_required"
        cloud.request_email_code("user@example.com")
        authed = cloud.login("user@example.com", code="123456")
        assert authed == {
            "status": "authenticated",
            "access_token": "cloud-tok-1",
            "uid": "888888",
        }
        devices = cloud.list_bind_devices("cloud-tok-1")
        assert devices == [
            {
                "serial": "01P00A0001",
                "name": "HIVE X1C",
                "model": "X1 Carbon",
                "online": True,
                "print_status": "IDLE",
            }
        ]
        with pytest.raises(PrinterAuthError):
            cloud.login("user@example.com", "wrong")


def test_upload_dir_with_crlf_is_rejected_before_ftps() -> None:
    """An upload_dir containing CR/LF must never reach the FTPS STOR command."""
    from backend.printers.bambu import _normalize_remote_path

    with pytest.raises(PrinterConfigError):
        _normalize_remote_path("/cache\r\nSTOR other.gcode", "benchy.gcode")
    with pytest.raises(PrinterConfigError):
        _normalize_remote_path("/ca\x00che", "benchy.gcode")

    with pytest.raises(PrinterConfigError):
        _make_adapter(
            config={
                "host": "192.168.1.50",
                "serial": "01S00A123456789",
                "upload_dir": "/cache\r\nQUIT",
            }
        )

    with pytest.raises(PrinterConfigError):
        _normalize_remote_path("/ca\nche", "benchy.gcode")

    adapter, _, ftps = _make_adapter(
        config={"host": "192.168.1.50", "serial": "01S00A123456789"}
    )
    with pytest.raises(PrinterConfigError):
        adapter.send_command("start", {"remote_path": "/cache\r\nDELE x"})
    assert ftps.uploads == []


def test_bambu_cloud_login_without_token_or_login_type_raises_auth_error() -> None:
    """A 200 login response with no accessToken and no loginType/tfaKey is an auth failure."""
    import httpx

    from backend.printers.bambu import BambuCloudClient

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": "weird payload"})

    with (
        BambuCloudClient(transport=httpx.MockTransport(handler)) as cloud,
        pytest.raises(PrinterAuthError, match="accessToken"),
    ):
        cloud.login("user@example.com", "pw")


def test_upload_dir_traversal_is_rejected() -> None:
    """Path traversal segments in upload_dir are rejected at config and upload time."""
    from backend.printers.bambu import _normalize_remote_path

    with pytest.raises(PrinterConfigError):
        _normalize_remote_path("/cache/../etc", "benchy.gcode")
    with pytest.raises(PrinterConfigError):
        _normalize_remote_path("./cache", "benchy.gcode")
    with pytest.raises(PrinterConfigError):
        _make_adapter(
            config={
                "host": "192.168.1.50",
                "serial": "01S00A123456789",
                "upload_dir": "/cache/../etc",
            }
        )


def test_bambu_camera_snapshot_rtsps_and_camera_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RTSPS mode builds a percent-encoded rtsps:// URL and delegates to capture_rtsp_snapshot."""
    import backend.printers.bambu as bambu_mod
    from backend.printers.base import CameraFrame

    rtsp_calls: list[tuple[str, float]] = []

    def fake_capture_rtsp(url: str, *, timeout_s: float = 8.0) -> CameraFrame:
        rtsp_calls.append((url, timeout_s))
        return CameraFrame(content=b"\xff\xd8\xff\xe0RTSPS", content_type="image/jpeg")

    monkeypatch.setattr(bambu_mod, "capture_rtsp_snapshot", fake_capture_rtsp)

    spec = PrinterConnectionSpec(
        printer_id="bambu-rtsps-1",
        provider="bambu",
        config={
            "host": "192.168.1.50",
            "serial": "01P00A0001",
            "camera_protocol": "rtsps",
            "timeout_s": 12.5,
        },
        credentials={"username": "user@name", "access_code": "pass:word/1%"},
    )
    with BambuAdapter.from_spec(spec) as adapter:
        frame = adapter.fetch_camera_snapshot()
        assert frame is not None
        assert frame.content == b"\xff\xd8\xff\xe0RTSPS"

    assert rtsp_calls == [
        ("rtsps://user%40name:pass%3Aword%2F1%25@192.168.1.50:322/streaming/live/1", 12.5)
    ]

    custom_port_spec = PrinterConnectionSpec(
        printer_id="bambu-rtsps-2",
        provider="bambu",
        config={
            "host": "192.168.1.50",
            "serial": "01P00A0001",
            "camera_protocol": "rtsps",
            "camera_port": 10322,
        },
        credentials={"access_code": "12345678"},
    )
    with BambuAdapter.from_spec(custom_port_spec) as adapter:
        adapter.fetch_camera_snapshot()

    assert rtsp_calls[-1] == (
        "rtsps://bblp:12345678@192.168.1.50:10322/streaming/live/1",
        10.0,
    )

    url_calls: list[tuple[str, float]] = []

    def fake_fetch_camera_url(url: str, *, timeout_s: float = 8.0, **_kwargs: Any) -> CameraFrame:
        url_calls.append((url, timeout_s))
        return CameraFrame(content=b"\xff\xd8\xff\xe0HTTP", content_type="image/jpeg")

    monkeypatch.setattr(bambu_mod, "fetch_camera_url", fake_fetch_camera_url)
    override_spec = PrinterConnectionSpec(
        printer_id="bambu-cam-url",
        provider="bambu",
        config={
            "host": "192.168.1.50",
            "serial": "01P00A0001",
            "camera_protocol": "rtsps",
            "camera_url": "http://192.168.1.60/snap.jpg",
        },
        credentials={"access_code": "12345678"},
    )
    with BambuAdapter.from_spec(override_spec) as adapter:
        frame = adapter.fetch_camera_snapshot()
        assert frame is not None
        assert frame.content == b"\xff\xd8\xff\xe0HTTP"
    assert url_calls == [("http://192.168.1.60/snap.jpg", 10.0)]


def test_bambu_lan_camera_transport_capture_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BambuLanCameraTransport validates auth packet, frame size, JPEG SOI header, and socket errors."""
    import socket as socket_mod
    import struct

    from backend.printers.bambu import BambuLanCameraTransport

    class FakeTlsSocket:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = list(chunks)
            self.sent = bytearray()
            self.timeout: float | None = None

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def settimeout(self, timeout: float) -> None:
            self.timeout = timeout

        def sendall(self, data: bytes) -> None:
            self.sent.extend(data)

        def recv(self, bufsize: int) -> bytes:
            if self._chunks:
                chunk = self._chunks.pop(0)
                if len(chunk) > bufsize:
                    self._chunks.insert(0, chunk[bufsize:])
                    return chunk[:bufsize]
                return chunk
            return b""

    class FakeRawSocket:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def _install_fake_sockets(
        chunks: list[bytes], *, connect_error: Exception | None = None
    ) -> list[FakeTlsSocket]:
        created_tls: list[FakeTlsSocket] = []

        class FakeCtx:
            def wrap_socket(self, _raw: object, *, server_hostname: str) -> FakeTlsSocket:
                assert server_hostname == "192.168.1.50"
                tls = FakeTlsSocket(chunks)
                created_tls.append(tls)
                return tls

        def fake_create_connection(addr: tuple[str, int], timeout: float) -> FakeRawSocket:
            assert addr == ("192.168.1.50", 6000)
            assert timeout == 7.5
            if connect_error is not None:
                raise connect_error
            return FakeRawSocket()

        monkeypatch.setattr("backend.printers.bambu._build_ssl_context", lambda _v: FakeCtx())
        monkeypatch.setattr(socket_mod, "create_connection", fake_create_connection)
        return created_tls

    transport = BambuLanCameraTransport()

    # 1. Valid JPEG delivered across split recv() chunks.
    jpeg_bytes = b"\xff\xd8\xff\xe0BAMBU_JPEG\xff\xd9"
    header = struct.pack("<IIII", len(jpeg_bytes), 0, 0, 0)
    tls_list = _install_fake_sockets([header[:6], header[6:] + jpeg_bytes[:4], jpeg_bytes[4:]])
    frame = transport.capture_frame(
        host="192.168.1.50",
        port=6000,
        username="bblp",
        password="secret",
        tls_verify=False,
        timeout_s=7.5,
    )
    assert frame is not None
    assert frame.content == jpeg_bytes
    assert frame.content_type == "image/jpeg"
    assert tls_list[0].timeout == 7.5
    sent = bytes(tls_list[0].sent)
    assert len(sent) == 80
    assert struct.unpack("<IIII", sent[:16]) == (0x40, 0x3000, 0, 0)
    assert sent[16:48] == b"bblp".ljust(32, b"\x00")
    assert sent[48:80] == b"secret".ljust(32, b"\x00")

    # 2. Frame size zero or > 5 MiB is rejected.
    for bad_size in (0, 5 * 1024 * 1024 + 1):
        _install_fake_sockets([struct.pack("<IIII", bad_size, 0, 0, 0)])
        with pytest.raises(PrinterUnavailableError, match="Invalid Bambu camera frame size"):
            transport.capture_frame(
                host="192.168.1.50",
                port=6000,
                username="bblp",
                password="secret",
                tls_verify=False,
                timeout_s=7.5,
            )

    # 3. Non-JPEG payload header is rejected.
    bad_payload = b"PNG\r\n\x1a\n"
    _install_fake_sockets([struct.pack("<IIII", len(bad_payload), 0, 0, 0), bad_payload])
    with pytest.raises(PrinterUnavailableError, match="not a valid JPEG"):
        transport.capture_frame(
            host="192.168.1.50",
            port=6000,
            username="bblp",
            password="secret",
            tls_verify=False,
            timeout_s=7.5,
        )

    # 4. Truncated stream (EOF mid-frame) raises PrinterUnavailableError.
    _install_fake_sockets([struct.pack("<IIII", 100, 0, 0, 0), b"\xff\xd8short"])
    with pytest.raises(PrinterUnavailableError, match="closed unexpectedly"):
        transport.capture_frame(
            host="192.168.1.50",
            port=6000,
            username="bblp",
            password="secret",
            tls_verify=False,
            timeout_s=7.5,
        )

    # 5. Socket / SSL failure is mapped to PrinterUnavailableError.
    _install_fake_sockets([], connect_error=ssl.SSLError("handshake failed"))
    with pytest.raises(PrinterUnavailableError, match="Failed to read Bambu camera"):
        transport.capture_frame(
            host="192.168.1.50",
            port=6000,
            username="bblp",
            password="secret",
            tls_verify=False,
            timeout_s=7.5,
        )
