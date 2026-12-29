"""Shared contract, errors, normalized telemetry, and helpers for 3D printer adapters."""

from __future__ import annotations

import ipaddress
import math
import re
import shutil
import socket
import subprocess
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Literal, Protocol, Self
from urllib.parse import urljoin, urlparse, urlunparse

import httpx

PrinterProvider = Literal["prusa_link", "prusa_connect", "klipper", "bambu"]
PrinterTransport = Literal["direct", "edge_tunnel"]
PrinterState = Literal[
    "offline",
    "available",
    "dispatch_pending",
    "printing",
    "finished_needs_clearing",
    "error",
    "maintenance",
    "held",
]
NormalizedCommand = Literal["start", "pause", "resume", "cancel"]

VALID_PROVIDERS: tuple[PrinterProvider, ...] = (
    "prusa_link",
    "prusa_connect",
    "klipper",
    "bambu",
)
VALID_TRANSPORTS: tuple[PrinterTransport, ...] = ("direct", "edge_tunnel")

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


class PrinterError(RuntimeError):
    """Base error for printer adapter failures."""


class PrinterConfigError(PrinterError):
    """Raised when a printer connection configuration or credential is invalid/missing."""


class PrinterAuthError(PrinterError):
    """Raised when a printer endpoint rejects authentication credentials."""


class PrinterUnavailableError(PrinterError):
    """Raised when a printer or its upstream API cannot be reached."""


class PrinterCommandError(PrinterError):
    """Raised when a printer command or file upload is invalid or rejected."""


def normalize_filament_name(value: Any) -> str | None:
    """Return a trimmed filament material/color name, ignoring placeholder strings."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or cleaned.lower() in {"---", "none", "null", "unknown", "n/a"}:
        return None
    return cleaned


@dataclass(frozen=True)
class Telemetry:
    """Normalized printer telemetry shared across all printer providers."""

    state: PrinterState
    progress_pct: float | None = None
    nozzle_c: float | None = None
    bed_c: float | None = None
    nozzle_target_c: float | None = None
    bed_target_c: float | None = None
    time_remaining_s: float | None = None
    time_elapsed_s: float | None = None
    current_file: str | None = None
    current_plate_id: str | None = None
    loaded_material: str | None = None
    loaded_color: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def to_db_payload(self) -> dict[str, Any]:
        """Serialize normalized telemetry for storage in ``printers.telemetry``."""
        payload: dict[str, Any] = {
            "nozzle_c": self.nozzle_c,
            "bed_c": self.bed_c,
            "nozzle_target_c": self.nozzle_target_c,
            "bed_target_c": self.bed_target_c,
            "progress_pct": self.progress_pct,
            "time_remaining_s": self.time_remaining_s,
            "time_elapsed_s": self.time_elapsed_s,
            "current_file": self.current_file,
            "raw": self.raw,
        }
        if self.loaded_material is not None:
            payload["loaded_material"] = self.loaded_material
        if self.loaded_color is not None:
            payload["loaded_color"] = self.loaded_color
        return payload

    def to_wire_dict(self) -> dict[str, Any]:
        """Serialize telemetry for JSON transport across the edge relay tunnel."""
        payload: dict[str, Any] = {
            "state": self.state,
            "progress_pct": self.progress_pct,
            "nozzle_c": self.nozzle_c,
            "bed_c": self.bed_c,
            "nozzle_target_c": self.nozzle_target_c,
            "bed_target_c": self.bed_target_c,
            "time_remaining_s": self.time_remaining_s,
            "time_elapsed_s": self.time_elapsed_s,
            "current_file": self.current_file,
            "current_plate_id": self.current_plate_id,
            "raw": self.raw,
        }
        if self.loaded_material is not None:
            payload["loaded_material"] = self.loaded_material
        if self.loaded_color is not None:
            payload["loaded_color"] = self.loaded_color
        return payload

    @classmethod
    def from_wire_dict(cls, data: dict[str, Any]) -> Telemetry:
        """Reconstruct a ``Telemetry`` instance from a JSON wire payload."""
        return cls(
            state=data.get("state", "offline"),
            progress_pct=as_float(data.get("progress_pct")),
            nozzle_c=as_float(data.get("nozzle_c")),
            bed_c=as_float(data.get("bed_c")),
            nozzle_target_c=as_float(data.get("nozzle_target_c")),
            bed_target_c=as_float(data.get("bed_target_c")),
            time_remaining_s=as_float(data.get("time_remaining_s")),
            time_elapsed_s=as_float(data.get("time_elapsed_s")),
            current_file=data.get("current_file"),
            current_plate_id=data.get("current_plate_id"),
            loaded_material=normalize_filament_name(data.get("loaded_material")),
            loaded_color=normalize_filament_name(data.get("loaded_color")),
            raw=data.get("raw") if isinstance(data.get("raw"), dict) else {},
        )


@dataclass(frozen=True)
class UploadResult:
    """Result of uploading a G-code/3MF file to a printer."""

    remote_path: str
    started: bool = False
    raw: dict[str, Any] = field(default_factory=dict)

    def to_wire_dict(self) -> dict[str, Any]:
        """Serialize upload result for JSON transport."""
        return {
            "remote_path": self.remote_path,
            "started": self.started,
            "raw": self.raw,
        }

    @classmethod
    def from_wire_dict(cls, data: dict[str, Any]) -> UploadResult:
        """Reconstruct an ``UploadResult`` from a JSON wire payload."""
        return cls(
            remote_path=str(data.get("remote_path") or ""),
            started=bool(data.get("started", False)),
            raw=data.get("raw") if isinstance(data.get("raw"), dict) else {},
        )


@dataclass(frozen=True)
class CameraFrame:
    """A single captured camera frame."""

    content: bytes
    content_type: str = "image/jpeg"


@dataclass(frozen=True)
class PrinterConnectionSpec:
    """Configuration and credentials for a single printer connection."""

    printer_id: str
    provider: PrinterProvider
    transport: PrinterTransport = "direct"
    config: dict[str, Any] = field(default_factory=dict)
    credentials: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True


class PrinterAdapter(Protocol):
    """Unified interface implemented by every printer API adapter."""

    provider: PrinterProvider

    def fetch_telemetry(self) -> Telemetry: ...

    def fetch_camera_snapshot(self) -> CameraFrame | None: ...

    def upload_gcode(
        self, filename: str, gcode: bytes, *, start_print: bool = False
    ) -> UploadResult: ...

    def send_command(
        self, command_type: str, payload: dict[str, Any] | None = None
    ) -> None: ...

    def close(self) -> None: ...


class BasePrinterAdapter:
    """Context-manager mixin for printer adapters."""

    def fetch_camera_snapshot(self) -> CameraFrame | None:
        """Return a single camera frame if supported and available, else ``None``."""
        return None

    def close(self) -> None:
        """Release any underlying network clients or connections."""

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def as_float(value: Any) -> float | None:
    """Convert a numeric value to a finite float, rejecting booleans and NaN/inf."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    if not math.isfinite(result):
        return None
    return result


def clamp_progress(value: Any) -> float | None:
    """Normalize a percentage progress value into ``[0.0, 100.0]``."""
    num = as_float(value)
    if num is None:
        return None
    clamped = max(0.0, min(100.0, num))
    return round(clamped, 2)


def dig(data: dict[str, Any], *keys: str) -> Any:
    """Safely traverse nested dictionaries by key path."""
    node: Any = data
    for key in keys:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def sanitize_filename(filename: str) -> str:
    """Extract a safe single-segment filename without path traversal or control chars."""
    if not isinstance(filename, str):
        raise PrinterCommandError("Filename must be a string.")
    normalized = filename.replace("\\", "/").strip()
    if not normalized or _CONTROL_CHAR_RE.search(normalized):
        raise PrinterCommandError("Invalid filename.")
    # Reject explicit directory traversal segments before taking basename.
    parts = [part for part in normalized.split("/") if part]
    if any(part in (".", "..") for part in parts):
        raise PrinterCommandError("Filename must not contain path traversal segments.")
    name = PurePosixPath(normalized).name
    if not name or name in (".", ".."):
        raise PrinterCommandError("Invalid filename.")
    return name


def normalize_command(command_type: str) -> NormalizedCommand:
    """Map PrintHive command names to the 4 canonical printer control actions."""
    cmd = (command_type or "").strip().lower()
    if cmd in ("start", "start_next", "dispatch"):
        return "start"
    if cmd in ("pause", "hold"):
        return "pause"
    if cmd == "resume":
        return "resume"
    if cmd in ("cancel", "offline"):
        return "cancel"
    raise PrinterCommandError(f"Unsupported printer command: {command_type!r}")


def require_str(mapping: dict[str, Any], key: str, label: str) -> str:
    """Read a required non-empty string from a config or credentials dict."""
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise PrinterConfigError(f"{label} is required.")
    return value.strip()


_ALLOWED_CAMERA_SCHEMES = ("http", "https", "rtsp", "rtsps")
_MAX_CAMERA_FRAME_BYTES = 10 * 1024 * 1024
_BLOCKED_IP_NETWORKS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fd00:ec2::254/128"),
    ipaddress.ip_network("100.100.100.200/32"),
)
_NON_ROUTABLE_SUFFIXES = (".local", ".test", ".invalid", ".example")
_DNS_CACHE_TTL_S = 60.0
_DNS_CACHE_MAX_SIZE = 512
_DNS_BLOCK_CACHE: dict[str, tuple[float, bool]] = {}


def _is_blocked_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr in network for network in _BLOCKED_IP_NETWORKS)


def _check_host_not_metadata(hostname: str, label: str) -> None:
    """Block link-local and cloud metadata IPs while allowing LAN RFC1918 and loopback."""
    clean = hostname.strip("[]")
    try:
        ip = ipaddress.ip_address(clean)
    except ValueError:
        lower = clean.lower().rstrip(".")
        if lower.endswith(_NON_ROUTABLE_SUFFIXES):
            return
        now = time.monotonic()
        cached = _DNS_BLOCK_CACHE.get(lower)
        if cached is not None and (now - cached[0]) < _DNS_CACHE_TTL_S:
            if cached[1]:
                raise PrinterConfigError(
                    f"{label} must not target a link-local or metadata address."
                )
            return
        try:
            infos = socket.getaddrinfo(lower, None)
        except OSError:
            return
        blocked = False
        for info in infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            try:
                resolved_ip = ipaddress.ip_address(sockaddr[0])
            except ValueError:
                continue
            if _is_blocked_ip(resolved_ip):
                blocked = True
                break
        if len(_DNS_BLOCK_CACHE) >= _DNS_CACHE_MAX_SIZE and lower not in _DNS_BLOCK_CACHE:
            expired = [
                k for k, (ts, _) in _DNS_BLOCK_CACHE.items() if (now - ts) >= _DNS_CACHE_TTL_S
            ]
            for k in expired:
                del _DNS_BLOCK_CACHE[k]
            if len(_DNS_BLOCK_CACHE) >= _DNS_CACHE_MAX_SIZE:
                _DNS_BLOCK_CACHE.clear()
        _DNS_BLOCK_CACHE[lower] = (now, blocked)
        if blocked:
            raise PrinterConfigError(
                f"{label} must not target a link-local or metadata address."
            )
        return
    if _is_blocked_ip(ip):
        raise PrinterConfigError(
            f"{label} must not target a link-local or metadata address."
        )


#: Camera content types that are safe to serve inline. SVG and other active
#: content types are rejected to prevent script execution in the API origin.
ALLOWED_CAMERA_CONTENT_TYPES = ("image/jpeg", "image/png", "image/webp", "image/gif")


def normalize_camera_content_type(content_type: str | None) -> str:
    """Return a safe raster image content type, rejecting SVG and other active types."""
    normalized = (content_type or "image/jpeg").split(";", 1)[0].strip().lower()
    if normalized not in ALLOWED_CAMERA_CONTENT_TYPES:
        raise PrinterUnavailableError(f"Unexpected camera content-type: {normalized!r}.")
    return normalized


def validate_http_url(value: str, label: str) -> str:
    """Require an absolute HTTP(S) URL without embedded credentials or metadata IPs."""
    try:
        parsed = urlparse(value)
        if (
            parsed.scheme.lower() in ("http", "https")
            and parsed.hostname
            and not any(char.isspace() for char in value)
        ):
            _ = parsed.port
            if parsed.username is None and parsed.password is None:
                _check_host_not_metadata(parsed.hostname, label)
                return value
    except ValueError:
        pass
    raise PrinterConfigError(f"{label} must be an absolute HTTP(S) URL without credentials.")


def validate_camera_url(url: str) -> str:
    """Validate a camera snapshot/stream URL and return the trimmed value."""
    if not isinstance(url, str):
        raise PrinterConfigError("Camera URL must be a string.")
    trimmed = url.strip()
    if not trimmed or _CONTROL_CHAR_RE.search(trimmed):
        raise PrinterConfigError("Camera URL is invalid.")
    try:
        parsed = urlparse(trimmed)
        if (
            parsed.scheme.lower() in _ALLOWED_CAMERA_SCHEMES
            and parsed.netloc
            and parsed.hostname
            and not any(char.isspace() for char in trimmed)
        ):
            _ = parsed.port  # raises ValueError for invalid or out-of-range ports
            _check_host_not_metadata(parsed.hostname, "Camera URL")
            return trimmed
    except ValueError:
        pass
    raise PrinterConfigError(
        "Camera URL must use http://, https://, rtsp://, or rtsps:// with a valid host and port."
    )


def redact_url_credentials(url: str | None) -> str | None:
    """Mask any embedded password in a camera URL for safe API/audit output."""
    if not url:
        return None
    parsed = urlparse(url)
    if parsed.password is None:
        return url
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = f":{parsed.port}" if parsed.port is not None else ""
    except ValueError:
        # Port present but out of range (e.g. :99999); keep the raw text.
        raw_port = parsed.netloc.rsplit("@", 1)[-1].rsplit(":", 1)[-1]
        port = f":{raw_port}" if raw_port.isdigit() else ""
    user = parsed.username or ""
    netloc = f"{user}:***@{host}{port}"
    return urlunparse(parsed._replace(netloc=netloc))


def extract_mjpeg_frame(
    chunks: Iterable[bytes], *, max_bytes: int = 5 * 1024 * 1024
) -> bytes | None:
    """Extract the first complete JPEG frame (SOI ``\\xff\\xd8`` .. EOI ``\\xff\\xd9``)."""
    buf = bytearray()
    for chunk in chunks:
        if not chunk:
            continue
        buf.extend(chunk)
        if len(buf) > max_bytes:
            return None
        start = buf.find(b"\xff\xd8")
        if start == -1:
            # Keep only the last byte in case 0xff straddles chunk boundaries.
            if len(buf) > 1:
                del buf[:-1]
            continue
        if start > 0:
            del buf[:start]
        end = buf.find(b"\xff\xd9", 2)
        if end != -1:
            return bytes(buf[: end + 2])
    return None


_MAX_CAMERA_REDIRECTS = 5


def _read_snapshot_frame(resp: httpx.Response) -> CameraFrame | None:
    """Read and validate a single snapshot frame from an open HTTP response stream."""
    if resp.status_code in (204, 404):
        return None
    if resp.status_code in (401, 403):
        raise PrinterAuthError(
            f"Camera endpoint rejected credentials ({resp.status_code})."
        )
    if resp.status_code >= 500:
        raise PrinterUnavailableError(
            f"Camera endpoint returned server error ({resp.status_code})."
        )
    if resp.status_code >= 400:
        raise PrinterUnavailableError(
            f"Camera endpoint returned HTTP {resp.status_code}."
        )
    content_type = (
        resp.headers.get("content-type") or "image/jpeg"
    ).split(";", 1)[0].strip().lower()
    if content_type.startswith("multipart/x-mixed-replace"):
        frame = extract_mjpeg_frame(resp.iter_bytes())
        if not frame:
            return None
        return CameraFrame(content=frame, content_type="image/jpeg")
    content_type = normalize_camera_content_type(content_type)
    buf = bytearray()
    for chunk in resp.iter_bytes():
        buf.extend(chunk)
        if len(buf) > _MAX_CAMERA_FRAME_BYTES:
            raise PrinterUnavailableError("Camera frame exceeded 10 MiB limit.")
    if not buf:
        return None
    return CameraFrame(content=bytes(buf), content_type=content_type)


def fetch_http_snapshot(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    auth: httpx.Auth | None = None,
    timeout_s: float = 8.0,
    transport: httpx.BaseTransport | None = None,
) -> CameraFrame | None:
    """Fetch a single frame from an HTTP(S) image or MJPEG stream URL."""
    validated = validate_camera_url(url)
    scheme = urlparse(validated).scheme.lower()
    if scheme not in ("http", "https"):
        raise PrinterConfigError("HTTP snapshot URL must use http:// or https://.")
    try:
        with httpx.Client(
            timeout=timeout_s, transport=transport, follow_redirects=False
        ) as client:
            # Keep camera credentials scoped to the original origin.
            current_url = validated
            current_headers = dict(headers or {})
            current_auth = auth
            for _ in range(_MAX_CAMERA_REDIRECTS):
                with client.stream(
                    "GET", current_url, headers=current_headers, auth=current_auth
                ) as resp:
                    location = resp.headers.get("location")
                    if resp.is_redirect and location:
                        next_url = urljoin(current_url, location)
                        try:
                            next_url = validate_camera_url(next_url)
                        except PrinterConfigError as exc:
                            raise PrinterUnavailableError(str(exc)) from exc
                        parsed_next = urlparse(next_url)
                        if (
                            parsed_next.scheme.lower() not in ("http", "https")
                            or not parsed_next.netloc
                        ):
                            raise PrinterUnavailableError(
                                "Camera redirect target is not a valid HTTP(S) URL."
                            )
                        if (parsed_next.scheme.lower(), parsed_next.netloc.lower()) != (
                            urlparse(current_url).scheme.lower(),
                            urlparse(current_url).netloc.lower(),
                        ):
                            current_headers = {}
                            current_auth = None
                        current_url = next_url
                        continue
                    return _read_snapshot_frame(resp)
            raise PrinterUnavailableError("Too many camera redirects.")
    except (httpx.TransportError, httpx.InvalidURL):
        raise PrinterUnavailableError("Camera endpoint unreachable.") from None


def capture_rtsp_snapshot(url: str, *, timeout_s: float = 8.0) -> CameraFrame:
    """Capture a single JPEG frame from an RTSP/RTSPS stream using ffmpeg."""
    validated = validate_camera_url(url)
    scheme = urlparse(validated).scheme.lower()
    if scheme not in ("rtsp", "rtsps"):
        raise PrinterConfigError("RTSP URL must use rtsp:// or rtsps://.")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise PrinterUnavailableError(
            "ffmpeg is required for RTSP/RTSPS camera streams."
        )
    try:
        proc = subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-loglevel",
                "error",
                "-rtsp_transport",
                "tcp",
                "-i",
                validated,
                "-frames:v",
                "1",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "pipe:1",
            ],
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise PrinterUnavailableError("Timed out reading RTSP camera stream.") from None
    if proc.returncode != 0 or not proc.stdout:
        raw_detail = proc.stderr.decode("utf-8", errors="replace").strip()
        safe_url = redact_url_credentials(validated) or validated
        detail = raw_detail.replace(validated, safe_url)
        detail = re.sub(r"(?i)(rtsp[s]?://[^:/@\s]+:)[^@\s]+@", r"\1***@", detail)
        raise PrinterUnavailableError(
            f"Failed to capture RTSP camera frame: {detail or 'no output'}"
        )
    return CameraFrame(content=proc.stdout, content_type="image/jpeg")


def fetch_camera_url(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    auth: httpx.Auth | None = None,
    timeout_s: float = 8.0,
    transport: httpx.BaseTransport | None = None,
) -> CameraFrame | None:
    """Capture a single frame from an HTTP(S), MJPEG, or RTSP(S) camera URL."""
    validated = validate_camera_url(url)
    scheme = urlparse(validated).scheme.lower()
    if scheme in ("rtsp", "rtsps"):
        return capture_rtsp_snapshot(validated, timeout_s=timeout_s)
    return fetch_http_snapshot(
        validated,
        headers=headers,
        auth=auth,
        timeout_s=timeout_s,
        transport=transport,
    )
