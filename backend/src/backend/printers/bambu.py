"""Bambu Lab LAN printer adapter (MQTT over TLS + Implicit FTPS)."""

from __future__ import annotations

import base64
import ftplib
import io
import json
import socket
import ssl
import struct
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import PurePosixPath
from typing import Any, Literal, Protocol, Self
from urllib.parse import quote, urlparse

import httpx
import paho.mqtt.client as mqtt

from .base import (
    BasePrinterAdapter,
    CameraFrame,
    PrinterAuthError,
    PrinterCommandError,
    PrinterConfigError,
    PrinterConnectionSpec,
    PrinterProvider,
    PrinterState,
    PrinterUnavailableError,
    Telemetry,
    UploadResult,
    as_float,
    capture_rtsp_snapshot,
    clamp_progress,
    fetch_camera_url,
    normalize_command,
    normalize_filament_name,
    require_str,
    sanitize_filename,
    validate_camera_url,
)

_BAMBU_STATE_MAP: dict[str, PrinterState] = {
    "IDLE": "available",
    "READY": "available",
    "PREPARE": "printing",
    "RUNNING": "printing",
    "PAUSE": "held",
    "FINISH": "finished_needs_clearing",
    "FAILED": "error",
    "OFFLINE": "offline",
}

# MQTT v3.1.1 (4, 5) and v5 (134, 135) auth-failure reason codes.
_MQTT_AUTH_FAILURE_CODES = frozenset({4, 5, 134, 135})

BAMBU_CLOUD_MQTT_HOSTS: dict[str, str] = {
    "us": "us.mqtt.bambulab.com",
    "global": "us.mqtt.bambulab.com",
    "cn": "cn.mqtt.bambulab.com",
}
BAMBU_CLOUD_API_URLS: dict[str, str] = {
    "us": "https://api.bambulab.com",
    "global": "https://api.bambulab.com",
    "cn": "https://api.bambulab.cn",
}
_CLOUD_USER_AGENT = "bambu_network_agent/01.09.05.01"


def _normalize_cloud_username(raw_uid: str) -> str:
    cleaned = raw_uid.strip()
    if not cleaned:
        raise PrinterConfigError("Bambu Cloud uid is required.")
    return cleaned if cleaned.startswith("u_") else f"u_{cleaned}"


class BambuCloudClient:
    """REST client for Bambu Lab Cloud authentication and bound device discovery."""

    def __init__(
        self,
        *,
        region: str = "us",
        base_url: str | None = None,
        timeout_s: float = 15.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        norm_region = (region or "us").strip().lower()
        if norm_region not in BAMBU_CLOUD_API_URLS:
            raise PrinterConfigError(f"Unsupported Bambu Cloud region: {region!r}")
        resolved_base = (base_url or BAMBU_CLOUD_API_URLS[norm_region]).strip().rstrip("/")
        self._client = httpx.Client(
            base_url=resolved_base,
            headers={"User-Agent": _CLOUD_USER_AGENT},
            timeout=timeout_s,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            resp = self._client.request(method, path, **kwargs)
        except httpx.TransportError as exc:
            raise PrinterUnavailableError(f"Bambu Cloud unreachable: {exc}") from exc
        if resp.status_code in (401, 403):
            raise PrinterAuthError(f"Bambu Cloud rejected credentials ({resp.status_code}).")
        if resp.status_code >= 500:
            raise PrinterUnavailableError(f"Bambu Cloud server error ({resp.status_code}).")
        if resp.status_code >= 400:
            raise PrinterAuthError(f"Bambu Cloud request failed ({resp.status_code}).")
        try:
            data = resp.json()
        except ValueError as exc:
            raise PrinterUnavailableError("Bambu Cloud returned invalid JSON.") from exc
        if not isinstance(data, dict):
            raise PrinterUnavailableError("Bambu Cloud returned unexpected payload.")
        return data

    def request_email_code(self, email: str) -> None:
        """Trigger a verification code email for 2FA/codeLogin."""
        cleaned = _non_empty_str(email)
        if not cleaned:
            raise PrinterConfigError("Bambu Cloud email is required.")
        self._request(
            "POST",
            "/v1/user-service/user/sendemail/code",
            json={"email": cleaned, "type": "codeLogin"},
        )

    def get_uid(self, access_token: str) -> str:
        """Fetch the numeric Bambu Cloud user ID (``uid``) for ``access_token``."""
        token = _non_empty_str(access_token)
        if not token:
            raise PrinterConfigError("Bambu Cloud access_token is required.")
        data = self._request(
            "GET",
            "/v1/design-user-service/my/preference",
            headers={"Authorization": f"Bearer {token}"},
        )
        uid = data.get("uid")
        if uid is None or str(uid).strip() == "":
            raise PrinterAuthError("Bambu Cloud preference response did not include uid.")
        return str(uid).strip()

    def login(
        self,
        email: str,
        password: str = "",
        *,
        code: str | None = None,
    ) -> dict[str, Any]:
        """Authenticate with Bambu Cloud via password or emailed verification code."""
        cleaned_email = _non_empty_str(email)
        if not cleaned_email:
            raise PrinterConfigError("Bambu Cloud email is required.")
        cleaned_code = _non_empty_str(code)
        if cleaned_code:
            payload: dict[str, Any] = {"account": cleaned_email, "code": cleaned_code}
        else:
            cleaned_pw = _non_empty_str(password)
            if not cleaned_pw:
                raise PrinterConfigError("Bambu Cloud password or verification code is required.")
            payload = {"account": cleaned_email, "password": cleaned_pw}

        data = self._request("POST", "/v1/user-service/user/login", json=payload)
        token = _non_empty_str(data.get("accessToken"))
        if not token:
            login_type = _non_empty_str(data.get("loginType"))
            if login_type in ("verifyCode", "tfa") or data.get("tfaKey"):
                return {"status": "verification_required", "login_type": login_type or "verifyCode"}
            raise PrinterAuthError("Bambu Cloud login did not return an accessToken.")

        uid = data.get("uid")
        resolved_uid = str(uid).strip() if uid is not None and str(uid).strip() else self.get_uid(token)
        return {
            "status": "authenticated",
            "access_token": token,
            "uid": resolved_uid,
        }

    def list_bind_devices(self, access_token: str) -> list[dict[str, Any]]:
        """List printers bound to the authenticated Bambu Cloud account."""
        token = _non_empty_str(access_token)
        if not token:
            raise PrinterConfigError("Bambu Cloud access_token is required.")
        data = self._request(
            "GET",
            "/v1/iot-service/api/user/bind",
            headers={"Authorization": f"Bearer {token}"},
        )
        raw_devices = data.get("devices")
        if not isinstance(raw_devices, list):
            return []
        devices: list[dict[str, Any]] = []
        for item in raw_devices:
            if not isinstance(item, dict):
                continue
            serial = _non_empty_str(item.get("dev_id"))
            if not serial:
                continue
            devices.append(
                {
                    "serial": serial,
                    "name": _non_empty_str(item.get("name")) or serial,
                    "model": _non_empty_str(item.get("dev_model_name"))
                    or _non_empty_str(item.get("dev_product_name"))
                    or "Bambu Lab",
                    "online": bool(item.get("online", False)),
                    "print_status": _non_empty_str(item.get("print_status")),
                }
            )
        return devices


class BambuMqttTransport(Protocol):
    """Transport abstraction for Bambu Lab LAN MQTT status and command calls."""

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
    ) -> dict[str, Any]: ...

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
    ) -> None: ...


class BambuFtpsTransport(Protocol):
    """Transport abstraction for Bambu Lab LAN Implicit FTPS file uploads."""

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
    ) -> None: ...


class BambuCameraTransport(Protocol):
    """Transport abstraction for Bambu Lab LAN port-6000 JPEG camera frames."""

    def capture_frame(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        tls_verify: bool,
        timeout_s: float,
    ) -> CameraFrame | None: ...


def _build_ssl_context(tls_verify: bool) -> ssl.SSLContext:
    """Create an SSL context honoring ``tls_verify`` for Bambu LAN self-signed certs."""
    context = ssl.create_default_context()
    if tls_verify:
        context.verify_mode = ssl.CERT_REQUIRED
    else:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def _is_mqtt_auth_failure(reason_code: Any) -> bool:
    """Return True when a paho-mqtt v2 ReasonCode indicates rejected credentials."""
    value = getattr(reason_code, "value", reason_code)
    if value in _MQTT_AUTH_FAILURE_CODES:
        return True
    text = str(reason_code).lower()
    return "not authorized" in text or "bad user name or password" in text


class PahoMqttTransport:
    """Default ``BambuMqttTransport`` backed by ``paho.mqtt.client`` (API v2)."""

    @contextmanager
    def _mqtt_session(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        tls_verify: bool,
        timeout_s: float,
        on_message: Any | None = None,
        on_subscribe: Any | None = None,
    ) -> Iterator[mqtt.Client]:
        connected = threading.Event()
        connect_reason: list[Any] = []

        def _on_connect(
            _client: Any,
            _userdata: Any,
            _flags: Any,
            reason_code: Any,
            _properties: Any,
        ) -> None:
            connect_reason.append(reason_code)
            connected.set()

        client = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
        client.tls_set_context(_build_ssl_context(tls_verify))
        client.username_pw_set(username, password)
        client.on_connect = _on_connect
        if on_message is not None:
            client.on_message = on_message
        if on_subscribe is not None:
            client.on_subscribe = on_subscribe

        loop_started = False
        try:
            try:
                client.connect(host, port, keepalive=max(10, int(timeout_s)))
            except (OSError, TimeoutError, ssl.SSLError, ValueError) as exc:
                raise PrinterUnavailableError(
                    f"Failed to connect to Bambu MQTT at {host}:{port}: {exc}"
                ) from exc

            client.loop_start()
            loop_started = True

            if not connected.wait(timeout_s) or not connect_reason:
                raise PrinterUnavailableError(
                    f"Timed out connecting to Bambu MQTT at {host}:{port}."
                )

            reason = connect_reason[0]
            if getattr(reason, "is_failure", False):
                if _is_mqtt_auth_failure(reason):
                    raise PrinterAuthError(
                        f"Bambu MQTT authentication failed ({reason})."
                    )
                raise PrinterUnavailableError(
                    f"Bambu MQTT connection rejected ({reason})."
                )

            yield client
        finally:
            with suppress(OSError, RuntimeError, ValueError):
                client.disconnect()
            if loop_started:
                with suppress(OSError, RuntimeError, ValueError):
                    client.loop_stop()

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
        """Request a full status push and return the first report containing ``print``."""
        report_event = threading.Event()
        subscribed_event = threading.Event()
        report_payload: dict[str, Any] | None = None
        report_topic = f"device/{serial}/report"
        request_topic = f"device/{serial}/request"

        def _on_subscribe(*_args: Any) -> None:
            subscribed_event.set()

        def _on_message(_client: Any, _userdata: Any, msg: Any) -> None:
            nonlocal report_payload
            try:
                parsed = json.loads(msg.payload.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return
            if isinstance(parsed, dict) and "print" in parsed:
                report_payload = parsed
                report_event.set()

        with self._mqtt_session(
            host=host,
            port=port,
            username=username,
            password=password,
            tls_verify=tls_verify,
            timeout_s=timeout_s,
            on_message=_on_message,
            on_subscribe=_on_subscribe,
        ) as client:
            sub_rc, _ = client.subscribe(report_topic)
            if sub_rc != mqtt.MQTT_ERR_SUCCESS:
                raise PrinterUnavailableError(
                    f"Failed to subscribe to Bambu report topic {report_topic} (rc={sub_rc})."
                )
            subscribed_event.wait(min(timeout_s, 2.0))
            push_payload = json.dumps({"pushing": {"command": "pushall", "sequence_id": "0"}})
            try:
                info = client.publish(request_topic, push_payload)
                info.wait_for_publish(timeout=timeout_s)
            except (RuntimeError, ValueError, OSError) as exc:
                raise PrinterUnavailableError(
                    f"Failed to publish Bambu pushall command: {exc}"
                ) from exc

            if not report_event.wait(timeout_s) or report_payload is None:
                raise PrinterUnavailableError(
                    f"Timed out waiting for Bambu status report from {host}:{port}."
                )
            return report_payload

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
        """Publish a JSON command payload to ``device/{serial}/request``."""
        request_topic = f"device/{serial}/request"
        with self._mqtt_session(
            host=host,
            port=port,
            username=username,
            password=password,
            tls_verify=tls_verify,
            timeout_s=timeout_s,
        ) as client:
            try:
                info = client.publish(request_topic, json.dumps(payload))
                info.wait_for_publish(timeout=timeout_s)
            except (RuntimeError, ValueError, OSError) as exc:
                raise PrinterUnavailableError(
                    f"Failed to publish Bambu MQTT command: {exc}"
                ) from exc


class _ImplicitFTP_TLS(ftplib.FTP_TLS):
    """``ftplib.FTP_TLS`` subclass supporting Implicit FTPS (TLS from connect) and session reuse."""

    def connect(
        self,
        host: str = "",
        port: int = 990,
        timeout: float = -999,
        source_address: tuple[str, int] | None = None,
    ) -> str:
        if host != "":
            self.host = host
        if port > 0:
            self.port = port
        if timeout != -999:
            self.timeout = timeout
        if source_address is not None:
            self.source_address = source_address

        raw_sock = socket.create_connection(
            (self.host, self.port),
            self.timeout,
            self.source_address,
        )
        self.af = raw_sock.family
        self.sock = self.context.wrap_socket(raw_sock, server_hostname=self.host)
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        return self.welcome

    def ntransfercmd(
        self,
        cmd: str,
        rest: int | None = None,
    ) -> tuple[socket.socket, int | None]:
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            session = getattr(self.sock, "session", None)
            conn = self.context.wrap_socket(
                conn,
                server_hostname=self.host,
                session=session,
            )
        return conn, size


class ImplicitFtpsTransport:
    """Default ``BambuFtpsTransport`` using Implicit FTPS on port 990 with TLS session reuse."""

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
        """Upload ``data`` to ``remote_path`` via Implicit FTPS."""
        ftp = _ImplicitFTP_TLS(context=_build_ssl_context(tls_verify))
        try:
            ftp.connect(host=host, port=port, timeout=timeout_s)
            ftp.login(user=username, passwd=password)
            ftp.prot_p()
            ftp.storbinary(f"STOR {remote_path}", io.BytesIO(data))
        except ftplib.error_perm as exc:
            if "530" in str(exc):
                raise PrinterAuthError(f"Bambu FTPS authentication failed: {exc}") from exc
            raise PrinterCommandError(f"Bambu FTPS upload rejected: {exc}") from exc
        except (ftplib.error_temp, ftplib.error_reply, ftplib.error_proto) as exc:
            raise PrinterCommandError(f"Bambu FTPS protocol error: {exc}") from exc
        except (OSError, TimeoutError, ssl.SSLError, EOFError) as exc:
            raise PrinterUnavailableError(
                f"Failed to upload to Bambu FTPS at {host}:{port}: {exc}"
            ) from exc
        finally:
            try:
                ftp.quit()
            except (OSError, *ftplib.all_errors, EOFError):
                with suppress(OSError, *ftplib.all_errors, EOFError):
                    ftp.close()


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise PrinterUnavailableError("Bambu camera stream closed unexpectedly.")
        buf.extend(chunk)
    return bytes(buf)


class BambuLanCameraTransport:
    """Default ``BambuCameraTransport`` for P1/A1 binary JPEG frames over TLS port 6000."""

    def capture_frame(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        tls_verify: bool,
        timeout_s: float,
    ) -> CameraFrame | None:
        """Connect to port 6000 over TLS, send the 80-byte auth packet, and read one JPEG."""
        ctx = _build_ssl_context(tls_verify)
        user_bytes = username.encode("utf-8")[:32].ljust(32, b"\x00")
        pass_bytes = password.encode("utf-8")[:32].ljust(32, b"\x00")
        auth_packet = struct.pack("<IIII", 0x40, 0x3000, 0, 0) + user_bytes + pass_bytes
        try:
            with (
                socket.create_connection((host, port), timeout=timeout_s) as raw_sock,
                ctx.wrap_socket(raw_sock, server_hostname=host) as tls_sock,
            ):
                tls_sock.settimeout(timeout_s)
                tls_sock.sendall(auth_packet)
                header = _recv_exact(tls_sock, 16)
                payload_size = struct.unpack("<IIII", header)[0]
                if payload_size <= 0 or payload_size > 5 * 1024 * 1024:
                    raise PrinterUnavailableError(
                        f"Invalid Bambu camera frame size: {payload_size}"
                    )
                jpeg = _recv_exact(tls_sock, payload_size)
                if not jpeg.startswith(b"\xff\xd8"):
                    raise PrinterUnavailableError("Bambu camera frame is not a valid JPEG.")
                return CameraFrame(content=jpeg, content_type="image/jpeg")
        except PrinterUnavailableError:
            raise
        except (OSError, TimeoutError, ssl.SSLError) as exc:
            raise PrinterUnavailableError(
                f"Failed to read Bambu camera at {host}:{port}: {exc}"
            ) from exc


def _parse_port(value: Any, default: int, label: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value > 65535:
        raise PrinterConfigError(f"{label} must be a valid TCP port (1-65535).")
    return value


def _parse_timeout(value: Any, default: float) -> float:
    if value is None:
        return default
    num = as_float(value)
    if num is None or num <= 0:
        raise PrinterConfigError("Bambu timeout_s must be a positive number.")
    return num


_BAMBU_COLOR_NAMES: dict[str, str] = {
    "000000": "Black",
    "ffffff": "White",
    "808080": "Gray",
    "c0c0c0": "Silver",
    "ff0000": "Red",
    "00ff00": "Green",
    "0000ff": "Blue",
    "ffff00": "Yellow",
    "ffa500": "Orange",
    "800080": "Purple",
}


def _extract_bambu_filament(print_data: dict[str, Any]) -> tuple[str | None, str | None]:
    """Extract loaded filament material and known color from Bambu MQTT status."""
    ams = print_data.get("ams") if isinstance(print_data.get("ams"), dict) else {}
    tray_now = str(print_data.get("tray_now") or ams.get("tray_now") or "").strip()
    active_tray: dict[str, Any] | None = None
    if tray_now == "254":
        vt = print_data.get("vt_tray")
        if isinstance(vt, dict):
            active_tray = vt
    elif tray_now.isdigit() and tray_now != "255":
        units = ams.get("ams")
        if isinstance(units, list):
            for unit in units:
                if not isinstance(unit, dict):
                    continue
                unit_id = str(unit.get("id") or "0")
                trays = unit.get("tray")
                if not isinstance(trays, list):
                    continue
                for tray in trays:
                    if not isinstance(tray, dict):
                        continue
                    tid = str(tray.get("id") or "")
                    if tid == tray_now or (
                        unit_id.isdigit()
                        and tid.isdigit()
                        and str(int(unit_id) * 4 + int(tid)) == tray_now
                    ):
                        active_tray = tray
                        break
                if active_tray is not None:
                    break
    if active_tray is None and tray_now != "255":
        vt = print_data.get("vt_tray")
        if isinstance(vt, dict):
            active_tray = vt
    if active_tray is None:
        return None, None
    material = normalize_filament_name(active_tray.get("tray_type"))
    raw_color = str(active_tray.get("tray_color") or "").strip().lower().lstrip("#")
    color = _BAMBU_COLOR_NAMES.get(raw_color[:6]) if len(raw_color) >= 6 else None
    return material, color


def _non_empty_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _check_no_control_chars(value: str, field: str) -> None:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise PrinterConfigError(f"Bambu {field} must not contain control characters.")


def _clean_upload_dir(upload_dir: str) -> str:
    cleaned_dir = upload_dir.strip().strip("/")
    _check_no_control_chars(cleaned_dir, "upload_dir")
    parts = [part for part in cleaned_dir.split("/") if part]
    if any(part in (".", "..") for part in parts):
        raise PrinterConfigError("Bambu upload_dir must not contain traversal segments.")
    return "/".join(parts)


def _normalize_remote_path(upload_dir: str, filename: str) -> str:
    safe_name = sanitize_filename(filename)
    normalized_dir = _clean_upload_dir(upload_dir)
    return f"/{normalized_dir}/{safe_name}" if normalized_dir else f"/{safe_name}"


def _build_start_command(
    remote_path: str,
    *,
    use_ams: bool,
    bed_leveling: bool,
) -> dict[str, Any]:
    name = PurePosixPath(remote_path).name
    if name.lower().endswith(".3mf"):
        return {
            "print": {
                "command": "project_file",
                "param": "Metadata/plate_1.gcode",
                "url": f"file:///sdcard{remote_path}",
                "subtask_name": name,
                "bed_leveling": bed_leveling,
                "flow_cali": False,
                "vibration_cali": False,
                "layer_inspect": False,
                "use_ams": use_ams,
                "sequence_id": "0",
            }
        }
    return {
        "print": {
            "command": "gcode_file",
            "param": remote_path,
            "sequence_id": "0",
        }
    }


def _decode_gcode_payload(raw_gcode: Any) -> bytes:
    if isinstance(raw_gcode, bytes):
        return raw_gcode
    if isinstance(raw_gcode, str):
        try:
            return base64.b64decode(raw_gcode, validate=True)
        except ValueError as exc:
            raise PrinterCommandError("Invalid base64-encoded gcode payload.") from exc
    raise PrinterCommandError("Start command 'gcode' payload must be bytes or base64 string.")


class BambuAdapter(BasePrinterAdapter):
    """Printer adapter for Bambu Lab printers over LAN MQTT/TLS + Implicit FTPS."""

    provider: PrinterProvider = "bambu"

    def __init__(
        self,
        *,
        host: str,
        serial: str,
        username: str,
        access_code: str,
        mode: Literal["lan", "cloud"] = "lan",
        ftps_host: str | None = None,
        mqtt_port: int = 8883,
        ftps_port: int = 990,
        tls_verify: bool = False,
        upload_dir: str = "/cache",
        use_ams: bool = False,
        bed_leveling: bool = True,
        timeout_s: float = 10.0,
        camera_url: str | None = None,
        camera_protocol: str = "lan_jpeg",
        camera_port: int = 6000,
        mqtt_transport: BambuMqttTransport | None = None,
        ftps_transport: BambuFtpsTransport | None = None,
        camera_transport: BambuCameraTransport | None = None,
    ) -> None:
        self._host = host
        self._serial = serial
        self._username = username
        self._access_code = access_code
        self._mode: Literal["lan", "cloud"] = mode
        self._ftps_host = ftps_host if mode == "cloud" else host
        self._mqtt_port = mqtt_port
        self._ftps_port = ftps_port
        self._tls_verify = tls_verify
        self._upload_dir = upload_dir
        self._use_ams = use_ams
        self._bed_leveling = bed_leveling
        self._timeout_s = timeout_s
        self._camera_url = camera_url
        self._camera_protocol = camera_protocol
        self._camera_port = camera_port
        self._mqtt: BambuMqttTransport = mqtt_transport or PahoMqttTransport()
        self._ftps: BambuFtpsTransport = ftps_transport or ImplicitFtpsTransport()
        self._camera: BambuCameraTransport = camera_transport or BambuLanCameraTransport()

    @classmethod
    def from_spec(
        cls,
        spec: PrinterConnectionSpec,
        *,
        mqtt_transport: BambuMqttTransport | None = None,
        ftps_transport: BambuFtpsTransport | None = None,
        camera_transport: BambuCameraTransport | None = None,
    ) -> BambuAdapter:
        """Construct a ``BambuAdapter`` from a ``PrinterConnectionSpec``."""
        raw_mode = spec.config.get("mode", "lan")
        mode_str = (
            raw_mode.strip().lower()
            if isinstance(raw_mode, str) and raw_mode.strip()
            else "lan"
        )
        if mode_str not in ("lan", "cloud"):
            raise PrinterConfigError(f"Unsupported Bambu mode: {raw_mode!r}")
        mode: Literal["lan", "cloud"] = "cloud" if mode_str == "cloud" else "lan"

        serial = require_str(spec.config, "serial", "Bambu printer serial")
        mqtt_port = _parse_port(spec.config.get("mqtt_port"), 8883, "Bambu mqtt_port")
        ftps_port = _parse_port(spec.config.get("ftps_port"), 990, "Bambu ftps_port")
        upload_dir = _non_empty_str(spec.config.get("upload_dir")) or "/cache"
        _clean_upload_dir(upload_dir)
        use_ams = bool(spec.config.get("use_ams", False))
        bed_leveling = bool(spec.config.get("bed_leveling", True))
        timeout_s = _parse_timeout(spec.config.get("timeout_s"), 10.0)

        raw_camera_url = spec.config.get("camera_url")
        camera_url: str | None = None
        if isinstance(raw_camera_url, str) and raw_camera_url.strip():
            camera_url = validate_camera_url(raw_camera_url)
        elif raw_camera_url is not None and not isinstance(raw_camera_url, str):
            raise PrinterConfigError("Bambu camera_url must be a string.")

        default_cam_proto = "none" if mode == "cloud" else "lan_jpeg"
        raw_cam_proto = spec.config.get("camera_protocol", default_cam_proto)
        camera_protocol = (
            raw_cam_proto.strip().lower()
            if isinstance(raw_cam_proto, str) and raw_cam_proto.strip()
            else default_cam_proto
        )
        if camera_protocol not in ("lan_jpeg", "rtsps", "none"):
            raise PrinterConfigError(f"Unsupported Bambu camera_protocol: {camera_protocol!r}")
        default_cam_port = 322 if camera_protocol == "rtsps" else 6000
        camera_port = _parse_port(
            spec.config.get("camera_port"), default_cam_port, "Bambu camera_port"
        )

        ftps_host: str | None = None
        if mode == "cloud":
            region = (_non_empty_str(spec.config.get("region")) or "us").lower()
            if region not in BAMBU_CLOUD_MQTT_HOSTS:
                raise PrinterConfigError(f"Unsupported Bambu Cloud region: {region!r}")
            host = (
                _non_empty_str(spec.config.get("mqtt_host"))
                or _non_empty_str(spec.config.get("host"))
                or BAMBU_CLOUD_MQTT_HOSTS[region]
            )
            tls_verify = bool(spec.config.get("tls_verify", True))
            ftps_host = _non_empty_str(spec.config.get("ftps_host"))
            raw_uid = (
                _non_empty_str(spec.credentials.get("uid"))
                or _non_empty_str(spec.config.get("uid"))
                or _non_empty_str(spec.credentials.get("username"))
            )
            if not raw_uid:
                raise PrinterConfigError("Bambu Cloud uid is required.")
            username = _normalize_cloud_username(raw_uid)
            access_code = (
                _non_empty_str(spec.credentials.get("access_token"))
                or _non_empty_str(spec.credentials.get("token"))
                or _non_empty_str(spec.credentials.get("access_code"))
            )
            if not access_code:
                raise PrinterConfigError("Bambu Cloud access_token is required.")
        else:
            host = require_str(spec.config, "host", "Bambu printer host")
            tls_verify = bool(spec.config.get("tls_verify", False))
            username = _non_empty_str(spec.credentials.get("username")) or "bblp"
            access_code = _non_empty_str(spec.credentials.get("access_code")) or _non_empty_str(
                spec.credentials.get("password")
            )
            if not access_code:
                raise PrinterConfigError("Bambu access_code is required.")

        return cls(
            host=host,
            serial=serial,
            username=username,
            access_code=access_code,
            mode=mode,
            ftps_host=ftps_host,
            mqtt_port=mqtt_port,
            ftps_port=ftps_port,
            tls_verify=tls_verify,
            upload_dir=upload_dir,
            use_ams=use_ams,
            bed_leveling=bed_leveling,
            timeout_s=timeout_s,
            camera_url=camera_url,
            camera_protocol=camera_protocol,
            camera_port=camera_port,
            mqtt_transport=mqtt_transport,
            ftps_transport=ftps_transport,
            camera_transport=camera_transport,
        )

    def _publish(self, payload: dict[str, Any]) -> None:
        self._mqtt.publish_command(
            host=self._host,
            port=self._mqtt_port,
            username=self._username,
            password=self._access_code,
            serial=self._serial,
            payload=payload,
            tls_verify=self._tls_verify,
            timeout_s=self._timeout_s,
        )

    def fetch_telemetry(self) -> Telemetry:
        """Fetch and normalize current printer telemetry via MQTT ``pushall``."""
        report = self._mqtt.request_status(
            host=self._host,
            port=self._mqtt_port,
            username=self._username,
            password=self._access_code,
            serial=self._serial,
            tls_verify=self._tls_verify,
            timeout_s=self._timeout_s,
        )
        raw_print = report.get("print")
        print_data = raw_print if isinstance(raw_print, dict) else {}

        raw_state = str(print_data.get("gcode_state") or "").strip().upper()
        state = _BAMBU_STATE_MAP.get(raw_state, "offline")

        remaining_min = as_float(print_data.get("mc_remaining_time"))
        time_remaining_s = (
            round(remaining_min * 60.0, 2)
            if remaining_min is not None and remaining_min >= 0
            else None
        )
        current_file = _non_empty_str(print_data.get("gcode_file")) or _non_empty_str(
            print_data.get("subtask_name")
        )
        loaded_material, loaded_color = _extract_bambu_filament(print_data)

        return Telemetry(
            state=state,
            progress_pct=clamp_progress(print_data.get("mc_percent")),
            nozzle_c=as_float(print_data.get("nozzle_temper")),
            bed_c=as_float(print_data.get("bed_temper")),
            nozzle_target_c=as_float(print_data.get("nozzle_target_temper")),
            bed_target_c=as_float(print_data.get("bed_target_temper")),
            time_remaining_s=time_remaining_s,
            current_file=current_file,
            loaded_material=loaded_material,
            loaded_color=loaded_color,
            raw=report,
        )

    def fetch_camera_snapshot(self) -> CameraFrame | None:
        """Capture a single camera frame via ``camera_url``, RTSPS (322), or LAN JPEG (6000)."""
        if self._camera_url:
            return fetch_camera_url(self._camera_url, timeout_s=self._timeout_s)
        if self._camera_protocol == "none":
            return None
        if self._camera_protocol == "rtsps":
            user = quote(self._username, safe="")
            pw = quote(self._access_code, safe="")
            url = f"rtsps://{user}:{pw}@{self._host}:{self._camera_port}/streaming/live/1"
            return capture_rtsp_snapshot(url, timeout_s=self._timeout_s)
        return self._camera.capture_frame(
            host=self._host,
            port=self._camera_port,
            username=self._username,
            password=self._access_code,
            tls_verify=self._tls_verify,
            timeout_s=self._timeout_s,
        )

    def upload_gcode(
        self,
        filename: str,
        gcode: bytes,
        *,
        start_print: bool = False,
    ) -> UploadResult:
        """Upload a ``.gcode`` or ``.3mf`` file via FTPS and optionally start printing."""
        if not self._ftps_host:
            raise PrinterCommandError(
                "Direct FTPS upload is not supported in Bambu Cloud mode; pass a hosted "
                "file_url via send_command('start', {'file_url': ...}) or use LAN mode."
            )
        remote_path = _normalize_remote_path(self._upload_dir, filename)
        upload_timeout = max(120.0, self._timeout_s, len(gcode) / (256 * 1024) + 30.0)
        self._ftps.upload_file(
            host=self._ftps_host,
            port=self._ftps_port,
            username=self._username,
            password=self._access_code,
            remote_path=remote_path,
            data=gcode,
            tls_verify=self._tls_verify,
            timeout_s=upload_timeout,
        )

        raw: dict[str, Any] = {"remote_path": remote_path}
        if start_print:
            cmd = _build_start_command(
                remote_path,
                use_ams=self._use_ams,
                bed_leveling=self._bed_leveling,
            )
            self._publish(cmd)
            raw["command"] = cmd

        return UploadResult(remote_path=remote_path, started=start_print, raw=raw)

    def send_command(
        self,
        command_type: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Send a normalized print control command (start/pause/resume/cancel) over MQTT."""
        cmd = normalize_command(command_type)
        data = payload or {}

        if cmd == "start":
            file_url = _non_empty_str(data.get("file_url")) or _non_empty_str(data.get("url"))
            if file_url and urlparse(file_url).scheme.lower() in ("http", "https"):
                subtask_name = (
                    _non_empty_str(data.get("filename"))
                    or PurePosixPath(urlparse(file_url).path).name
                    or "print.gcode.3mf"
                )
                param = _non_empty_str(data.get("param")) or "Metadata/plate_1.gcode"
                self._publish(
                    {
                        "print": {
                            "command": "project_file",
                            "param": param,
                            "url": file_url,
                            "subtask_name": subtask_name,
                            "bed_leveling": self._bed_leveling,
                            "flow_cali": False,
                            "vibration_cali": False,
                            "layer_inspect": False,
                            "use_ams": self._use_ams,
                            "sequence_id": "0",
                        }
                    }
                )
                return

            if "gcode" in data and "filename" in data:
                gcode_bytes = _decode_gcode_payload(data["gcode"])
                filename = _non_empty_str(data.get("filename"))
                if not filename:
                    raise PrinterCommandError("Start command 'filename' must be a non-empty string.")
                self.upload_gcode(filename, gcode_bytes, start_print=True)
                return

            raw_target = _non_empty_str(data.get("remote_path")) or _non_empty_str(data.get("file"))
            if not raw_target:
                raise PrinterCommandError(
                    "Start command requires 'remote_path'/'file' or 'filename'+'gcode'."
                )
            if raw_target.startswith("/"):
                parts = [p for p in raw_target.split("/") if p]
                if any(p in (".", "..") for p in parts) or not parts:
                    raise PrinterCommandError("Invalid remote_path.")
                _check_no_control_chars(raw_target, "remote_path")
                target_path = "/" + "/".join(parts)
            else:
                target_path = _normalize_remote_path(self._upload_dir, raw_target)

            self._publish(
                _build_start_command(
                    target_path,
                    use_ams=self._use_ams,
                    bed_leveling=self._bed_leveling,
                )
            )
            return

        if cmd == "pause":
            self._publish({"print": {"command": "pause", "sequence_id": "0"}})
            return

        if cmd == "resume":
            self._publish({"print": {"command": "resume", "sequence_id": "0"}})
            return

        self._publish({"print": {"command": "stop", "param": "", "sequence_id": "0"}})
