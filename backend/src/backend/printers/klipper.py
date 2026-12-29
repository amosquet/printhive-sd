"""Klipper (Moonraker) printer API adapter."""

from __future__ import annotations

import base64
import binascii
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from backend.printers.base import (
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
    clamp_progress,
    dig,
    fetch_camera_url,
    normalize_command,
    require_str,
    sanitize_filename,
    validate_camera_url,
    validate_http_url,
)

_PRINT_STATS_STATE_MAP: dict[str, PrinterState] = {
    "standby": "available",
    "cancelled": "available",
    "printing": "printing",
    "paused": "held",
    "complete": "finished_needs_clearing",
    "error": "error",
}

_TELEMETRY_QUERY_PATH = (
    "/printer/objects/query"
    "?print_stats&extruder&heater_bed&virtual_sdcard&display_status&webhooks"
)


class KlipperAdapter(BasePrinterAdapter):
    """Adapter for Klipper printers exposed via the Moonraker HTTP API."""

    provider: PrinterProvider = "klipper"

    def __init__(
        self,
        *,
        base_url: str,
        auth_type: str = "none",
        root: str = "gcodes",
        upload_path: str | None = None,
        camera_url: str | None = None,
        timeout_s: float = 10.0,
        headers: dict[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.auth_type = auth_type
        self.root = root
        self.upload_path = upload_path
        self.camera_url = camera_url
        self.timeout_s = timeout_s
        self._headers = dict(headers or {})
        self._transport = transport
        self._client = httpx.Client(
            base_url=self.base_url,
            headers=self._headers,
            timeout=self.timeout_s,
            transport=transport,
        )

    @classmethod
    def from_spec(
        cls,
        spec: PrinterConnectionSpec,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> KlipperAdapter:
        """Build a ``KlipperAdapter`` from a ``PrinterConnectionSpec``."""
        config = spec.config
        credentials = spec.credentials

        base_url = validate_http_url(
            require_str(config, "base_url", "Klipper base_url").rstrip("/"),
            "Klipper base_url",
        )
        auth_type = str(config.get("auth_type") or "none").strip().lower()
        root = str(config.get("root") or "gcodes").strip() or "gcodes"

        raw_upload_path = config.get("upload_path")
        upload_path: str | None = None
        if isinstance(raw_upload_path, str):
            stripped = raw_upload_path.strip().strip("/")
            if stripped:
                upload_path = stripped

        raw_timeout = config.get("timeout_s")
        if raw_timeout is None:
            timeout_s = 10.0
        else:
            parsed_timeout = as_float(raw_timeout)
            if parsed_timeout is None or parsed_timeout <= 0:
                raise PrinterConfigError("Klipper timeout_s must be a positive number.")
            timeout_s = parsed_timeout

        headers: dict[str, str] = {}
        if auth_type == "none":
            pass
        elif auth_type == "api_key":
            api_key = require_str(credentials, "api_key", "Klipper api_key")
            headers["X-Api-Key"] = api_key
        elif auth_type == "bearer":
            token = require_str(credentials, "access_token", "Klipper access_token")
            headers["Authorization"] = f"Bearer {token}"
        else:
            raise PrinterConfigError(f"Unsupported Klipper auth_type: {auth_type!r}")

        raw_camera_url = config.get("camera_url")
        camera_url: str | None = None
        if isinstance(raw_camera_url, str) and raw_camera_url.strip():
            camera_url = validate_camera_url(raw_camera_url)
        elif raw_camera_url is not None and not isinstance(raw_camera_url, str):
            raise PrinterConfigError("Klipper camera_url must be a string.")

        return cls(
            base_url=base_url,
            auth_type=auth_type,
            root=root,
            upload_path=upload_path,
            camera_url=camera_url,
            timeout_s=timeout_s,
            headers=headers,
            transport=transport,
        )

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """Execute an HTTP request against Moonraker and map errors."""
        try:
            response = self._client.request(method, path, **kwargs)
        except httpx.TransportError as exc:
            raise PrinterUnavailableError(
                f"Moonraker request failed ({method} {path}): {exc}"
            ) from exc

        status = response.status_code
        if status in (401, 403):
            raise PrinterAuthError(f"Moonraker rejected credentials ({status}).")
        if status >= 500:
            raise PrinterUnavailableError(
                f"Moonraker server error ({status}) on {method} {path}."
            )
        if status >= 400:
            raise PrinterCommandError(
                f"Moonraker rejected request ({status}) on {method} {path}: {response.text}"
            )
        return response

    @staticmethod
    def _parse_json_dict(response: httpx.Response) -> dict[str, Any]:
        """Decode a JSON object response, returning an empty dict on non-dict payloads."""
        try:
            payload = response.json()
        except ValueError as exc:
            raise PrinterCommandError("Moonraker returned invalid JSON.") from exc
        return payload if isinstance(payload, dict) else {}

    def fetch_telemetry(self) -> Telemetry:
        """Query Moonraker printer objects and normalize them into ``Telemetry``."""
        response = self._request("GET", _TELEMETRY_QUERY_PATH)
        data = self._parse_json_dict(response)
        status = dig(data, "result", "status")
        if not isinstance(status, dict):
            status = {}

        webhooks = status.get("webhooks") if isinstance(status.get("webhooks"), dict) else {}
        print_stats = (
            status.get("print_stats") if isinstance(status.get("print_stats"), dict) else {}
        )
        extruder = status.get("extruder") if isinstance(status.get("extruder"), dict) else {}
        heater_bed = (
            status.get("heater_bed") if isinstance(status.get("heater_bed"), dict) else {}
        )
        virtual_sdcard = (
            status.get("virtual_sdcard")
            if isinstance(status.get("virtual_sdcard"), dict)
            else {}
        )
        display_status = (
            status.get("display_status")
            if isinstance(status.get("display_status"), dict)
            else {}
        )

        state = _resolve_state(webhooks, print_stats)

        raw_filename = print_stats.get("filename")
        current_file = (
            raw_filename.strip()
            if isinstance(raw_filename, str) and raw_filename.strip()
            else None
        )

        raw_progress = as_float(virtual_sdcard.get("progress"))
        if raw_progress is None:
            raw_progress = as_float(display_status.get("progress"))

        progress_pct = (
            clamp_progress(raw_progress * 100.0) if raw_progress is not None else None
        )
        if state == "available" and current_file is None:
            progress_pct = None

        time_elapsed_s = as_float(print_stats.get("print_duration"))
        time_remaining_s: float | None = None
        if (
            state == "printing"
            and raw_progress is not None
            and 0.0 < raw_progress < 1.0
            and time_elapsed_s is not None
            and time_elapsed_s > 0.0
        ):
            time_remaining_s = round(
                time_elapsed_s * (1.0 - raw_progress) / raw_progress, 1
            )

        return Telemetry(
            state=state,
            progress_pct=progress_pct,
            nozzle_c=as_float(extruder.get("temperature")),
            bed_c=as_float(heater_bed.get("temperature")),
            nozzle_target_c=as_float(extruder.get("target")),
            bed_target_c=as_float(heater_bed.get("target")),
            time_remaining_s=time_remaining_s,
            time_elapsed_s=time_elapsed_s,
            current_file=current_file,
            raw=data,
        )

    def fetch_camera_snapshot(self) -> CameraFrame | None:
        """Fetch a camera frame from explicit ``camera_url`` or Moonraker ``/server/webcams/list``."""
        if self.camera_url:
            return fetch_camera_url(
                self.camera_url,
                timeout_s=self.timeout_s,
                transport=self._transport,
            )
        try:
            response = self._request("GET", "/server/webcams/list")
        except PrinterCommandError:
            return None
        payload = self._parse_json_dict(response)
        webcams = dig(payload, "result", "webcams")
        if not isinstance(webcams, list):
            webcams = dig(payload, "result", "webcam")
        if not isinstance(webcams, list):
            return None
        base_parsed = urlparse(self.base_url)
        base_origin = (base_parsed.scheme.lower(), base_parsed.netloc.lower())
        for cam in webcams:
            if not isinstance(cam, dict) or cam.get("enabled") is False:
                continue
            raw_url = cam.get("snapshot_url") or cam.get("stream_url")
            if not isinstance(raw_url, str) or not raw_url.strip():
                continue
            resolved = urljoin(f"{self.base_url}/", raw_url.strip())
            resolved_parsed = urlparse(resolved)
            same_origin = (
                resolved_parsed.scheme.lower(),
                resolved_parsed.netloc.lower(),
            ) == base_origin
            return fetch_camera_url(
                resolved,
                headers=self._headers if same_origin else None,
                timeout_s=self.timeout_s,
                transport=self._transport,
            )
        return None

    def upload_gcode(
        self, filename: str, gcode: bytes, *, start_print: bool = False
    ) -> UploadResult:
        """Upload G-code to Moonraker, optionally starting the print immediately."""
        safe_name = sanitize_filename(filename)
        form_data: dict[str, str] = {
            "root": self.root,
            "print": "true" if start_print else "false",
        }
        if self.upload_path:
            form_data["path"] = self.upload_path

        upload_timeout = max(120.0, self.timeout_s, len(gcode) / (256 * 1024) + 30.0)
        response = self._request(
            "POST",
            "/server/files/upload",
            files={"file": (safe_name, gcode, "application/octet-stream")},
            data=form_data,
            timeout=upload_timeout,
        )
        payload = self._parse_json_dict(response)
        item_path = dig(payload, "item", "path")
        if isinstance(item_path, str) and item_path.strip():
            remote_path = item_path.strip()
        elif self.upload_path:
            remote_path = f"{self.upload_path}/{safe_name}"
        else:
            remote_path = safe_name

        return UploadResult(remote_path=remote_path, started=start_print, raw=payload)

    def send_command(
        self, command_type: str, payload: dict[str, Any] | None = None
    ) -> None:
        """Send a normalized control command to Moonraker."""
        action = normalize_command(command_type)
        body = payload or {}

        if action == "start":
            if body.get("gcode") is not None:
                filename = _extract_str(body, "filename")
                if not filename:
                    raise PrinterCommandError(
                        "Start command with gcode requires a non-empty filename."
                    )
                gcode_bytes = _decode_gcode(body["gcode"])
                self.upload_gcode(filename, gcode_bytes, start_print=True)
                return

            target = (
                _extract_str(body, "filename")
                or _extract_str(body, "remote_path")
                or _extract_str(body, "file")
            )
            if not target:
                raise PrinterCommandError(
                    "Start command requires filename, remote_path, or file."
                )
            self._request("POST", "/printer/print/start", params={"filename": target})
            return

        if action == "pause":
            self._request("POST", "/printer/print/pause")
            return

        if action == "resume":
            self._request("POST", "/printer/print/resume")
            return

        if action == "cancel":
            if (
                command_type.strip().lower() == "offline"
                and body.get("emergency_stop") is True
            ):
                self._request("POST", "/printer/emergency_stop")
            else:
                self._request("POST", "/printer/print/cancel")
            return

    def close(self) -> None:
        """Close the underlying HTTPX client."""
        self._client.close()


def _resolve_state(
    webhooks: dict[str, Any], print_stats: dict[str, Any]
) -> PrinterState:
    """Map Moonraker ``webhooks.state`` and ``print_stats.state`` to ``PrinterState``."""
    webhooks_state = str(webhooks.get("state") or "").strip().lower()
    if webhooks_state in ("shutdown", "error"):
        return "error"
    if webhooks_state == "startup":
        return "offline"

    print_state = str(print_stats.get("state") or "").strip().lower()
    return _PRINT_STATS_STATE_MAP.get(print_state, "offline")


def _extract_str(mapping: dict[str, Any], key: str) -> str | None:
    """Return a stripped non-empty string for ``key`` or ``None``."""
    value = mapping.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _decode_gcode(raw: Any) -> bytes:
    """Accept raw G-code bytes or a base64-encoded string."""
    if isinstance(raw, bytes):
        return raw
    if isinstance(raw, str):
        try:
            return base64.b64decode(raw, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise PrinterCommandError("Invalid base64 gcode payload.") from exc
    raise PrinterCommandError("gcode payload must be bytes or base64 string.")
