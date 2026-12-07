"""Shared contract, errors, normalized telemetry, and helpers for 3D printer adapters."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Literal, Protocol, Self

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
    raw: dict[str, Any] = field(default_factory=dict)

    def to_db_payload(self) -> dict[str, Any]:
        """Serialize normalized telemetry for storage in ``printers.telemetry``."""
        return {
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

    def to_wire_dict(self) -> dict[str, Any]:
        """Serialize telemetry for JSON transport across the edge relay tunnel."""
        return {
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

    def upload_gcode(
        self, filename: str, gcode: bytes, *, start_print: bool = False
    ) -> UploadResult: ...

    def send_command(
        self, command_type: str, payload: dict[str, Any] | None = None
    ) -> None: ...

    def close(self) -> None: ...


class BasePrinterAdapter:
    """Context-manager mixin for printer adapters."""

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
