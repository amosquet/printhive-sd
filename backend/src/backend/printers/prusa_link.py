"""PrusaLink v1 HTTP adapter for Prusa printers."""

from __future__ import annotations

import base64
import binascii
from typing import Any
from urllib.parse import quote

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
    normalize_camera_content_type,
    normalize_command,
    normalize_filament_name,
    require_str,
    sanitize_filename,
    validate_camera_url,
    validate_http_url,
)

_STATE_MAP: dict[str, PrinterState] = {
    "IDLE": "available",
    "READY": "available",
    "OPERATIONAL": "available",
    "STOPPED": "available",
    "PRINTING": "printing",
    "PAUSED": "held",
    "BUSY": "held",
    "ATTENTION": "held",
    "FINISHED": "finished_needs_clearing",
    "ERROR": "error",
    "OFFLINE": "offline",
}


def _safe_json_dict(response: httpx.Response) -> dict[str, Any]:
    """Parse a JSON object from an HTTP response, returning ``{}`` on empty or invalid bodies."""
    if not response.content:
        return {}
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _first_float(*values: Any) -> float | None:
    """Return the first value that converts to a finite float, preserving 0.0."""
    for value in values:
        num = as_float(value)
        if num is not None:
            return num
    return None


def _extract_filename(job_data: dict[str, Any]) -> str | None:
    """Extract the active job filename from a PrusaLink status or job payload."""
    for candidate in (
        dig(job_data, "file", "display_name"),
        dig(job_data, "file", "name"),
        job_data.get("file_name"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _decode_gcode(raw_gcode: Any) -> bytes:
    """Validate and decode G-code provided as raw bytes or a base64 string."""
    if isinstance(raw_gcode, (bytes, bytearray)):
        return bytes(raw_gcode)
    if isinstance(raw_gcode, str):
        try:
            return base64.b64decode(raw_gcode, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise PrinterCommandError("Invalid base64 G-code payload.") from exc
    raise PrinterCommandError("G-code payload must be bytes or a base64 string.")


class PrusaLinkAdapter(BasePrinterAdapter):
    """Adapter for the PrusaLink v1 local HTTP API."""

    provider: PrinterProvider = "prusa_link"

    def __init__(
        self,
        *,
        client: httpx.Client,
        storage: str = "usb",
        camera_url: str | None = None,
        timeout_s: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._client = client
        self._storage = storage
        self._camera_url = camera_url
        self._timeout_s = timeout_s
        self._transport = transport

    @classmethod
    def from_spec(
        cls,
        spec: PrinterConnectionSpec,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> PrusaLinkAdapter:
        """Build a ``PrusaLinkAdapter`` from a ``PrinterConnectionSpec``."""
        base_url = validate_http_url(
            require_str(spec.config, "base_url", "PrusaLink base_url").rstrip("/"),
            "PrusaLink base_url",
        )

        raw_auth = spec.config.get("auth_type", "api_key")
        if not isinstance(raw_auth, str):
            raise PrinterConfigError("PrusaLink auth_type must be a string.")
        auth_type = raw_auth.strip().lower() or "api_key"

        raw_storage = spec.config.get("storage", "usb")
        storage = (
            raw_storage.strip().strip("/")
            if isinstance(raw_storage, str) and raw_storage.strip().strip("/")
            else "usb"
        )

        raw_timeout = spec.config.get("timeout_s", 10.0)
        timeout_s = as_float(raw_timeout)
        if timeout_s is None or timeout_s <= 0:
            raise PrinterConfigError("PrusaLink timeout_s must be a positive number.")

        headers: dict[str, str] = {}
        auth: httpx.Auth | None = None

        if auth_type == "api_key":
            api_key = require_str(spec.credentials, "api_key", "PrusaLink api_key")
            headers["X-Api-Key"] = api_key
        elif auth_type in ("digest", "password"):
            raw_user = spec.credentials.get("username")
            username = (
                raw_user.strip()
                if isinstance(raw_user, str) and raw_user.strip()
                else "maker"
            )
            password = spec.credentials.get("password")
            if not isinstance(password, str) or password == "":
                raise PrinterConfigError("PrusaLink password is required.")
            auth = httpx.DigestAuth(username, password)
        else:
            raise PrinterConfigError(f"Unsupported PrusaLink auth_type: {auth_type!r}")

        raw_camera_url = spec.config.get("camera_url")
        camera_url: str | None = None
        if isinstance(raw_camera_url, str) and raw_camera_url.strip():
            camera_url = validate_camera_url(raw_camera_url)
        elif raw_camera_url is not None and not isinstance(raw_camera_url, str):
            raise PrinterConfigError("PrusaLink camera_url must be a string.")

        client = httpx.Client(
            base_url=base_url,
            headers=headers,
            auth=auth,
            timeout=timeout_s,
            transport=transport,
        )
        return cls(
            client=client,
            storage=storage,
            camera_url=camera_url,
            timeout_s=timeout_s,
            transport=transport,
        )

    def _normalize_path(self, path: str) -> str:
        """Prefix ``/api/v1`` unless already present."""
        clean = path if path.startswith("/") else f"/{path}"
        if clean == "/api/v1" or clean.startswith("/api/v1/"):
            return clean
        return f"/api/v1{clean}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        allow_statuses: tuple[int, ...] = (),
        **kwargs: Any,
    ) -> httpx.Response:
        """Execute an HTTP request against PrusaLink and map errors to PrinterError."""
        target = self._normalize_path(path)
        try:
            response = self._client.request(method, target, **kwargs)
        except httpx.TransportError as exc:
            raise PrinterUnavailableError(
                f"PrusaLink request failed ({method} {target}): {exc}"
            ) from exc

        status = response.status_code
        if status in allow_statuses:
            return response
        if status in (401, 403):
            raise PrinterAuthError(
                f"PrusaLink authentication failed ({status}) on {method} {target}."
            )
        if status >= 500:
            raise PrinterUnavailableError(
                f"PrusaLink server error ({status}) on {method} {target}."
            )
        if status >= 400:
            raise PrinterCommandError(
                f"PrusaLink rejected request ({status}) on {method} {target}."
            )
        return response

    def _fetch_active_job(self) -> dict[str, Any] | None:
        """Fetch ``/api/v1/job``, returning ``None`` on 204/404 or empty responses."""
        response = self._request("GET", "/api/v1/job", allow_statuses=(204, 404))
        if response.status_code in (204, 404) or not response.content:
            return None
        data = _safe_json_dict(response)
        return data or None

    def _get_active_job_id(self) -> int | str | None:
        """Return the active PrusaLink job ID, or ``None`` if idle."""
        job = self._fetch_active_job()
        if not job:
            return None
        job_id = job.get("id")
        if isinstance(job_id, (int, str)) and not isinstance(job_id, bool) and str(job_id):
            return job_id
        return None

    def fetch_telemetry(self) -> Telemetry:
        """Poll ``GET /api/v1/status`` (and ``/api/v1/job`` if needed) into ``Telemetry``."""
        response = self._request("GET", "/api/v1/status")
        status_data = _safe_json_dict(response)

        printer = (
            status_data.get("printer")
            if isinstance(status_data.get("printer"), dict)
            else {}
        )
        job = (
            status_data.get("job")
            if isinstance(status_data.get("job"), dict)
            else {}
        )

        raw_state = str(printer.get("state") or "").strip().upper()
        state: PrinterState = _STATE_MAP.get(raw_state, "offline")

        nozzle_c = _first_float(
            printer.get("temp_nozzle"),
            dig(printer, "temperature", "nozzle", "actual"),
            dig(status_data, "temperature", "nozzle", "actual"),
        )
        nozzle_target_c = _first_float(
            printer.get("target_nozzle"),
            dig(printer, "temperature", "nozzle", "target"),
            dig(status_data, "temperature", "nozzle", "target"),
        )
        bed_c = _first_float(
            printer.get("temp_bed"),
            dig(printer, "temperature", "bed", "actual"),
            dig(status_data, "temperature", "bed", "actual"),
        )
        bed_target_c = _first_float(
            printer.get("target_bed"),
            dig(printer, "temperature", "bed", "target"),
            dig(status_data, "temperature", "bed", "target"),
        )

        progress_pct = clamp_progress(job.get("progress"))
        time_remaining_s = as_float(job.get("time_remaining"))
        time_elapsed_s = as_float(job.get("time_printing"))
        current_file = _extract_filename(job)

        raw_payload: dict[str, Any] = dict(status_data)
        if state in ("printing", "held") and (not job or current_file is None):
            job_detail = self._fetch_active_job()
            if job_detail:
                raw_payload["job_detail"] = job_detail
                current_file = current_file or _extract_filename(job_detail)
                if progress_pct is None:
                    progress_pct = clamp_progress(job_detail.get("progress"))
                if time_remaining_s is None:
                    time_remaining_s = as_float(job_detail.get("time_remaining"))
                if time_elapsed_s is None:
                    time_elapsed_s = as_float(job_detail.get("time_printing"))

        loaded_material = (
            normalize_filament_name(printer.get("material"))
            or normalize_filament_name(printer.get("filament"))
            or normalize_filament_name(dig(status_data, "telemetry", "material"))
        )

        return Telemetry(
            state=state,
            progress_pct=progress_pct,
            nozzle_c=nozzle_c,
            bed_c=bed_c,
            nozzle_target_c=nozzle_target_c,
            bed_target_c=bed_target_c,
            time_remaining_s=time_remaining_s,
            time_elapsed_s=time_elapsed_s,
            current_file=current_file,
            loaded_material=loaded_material,
            raw=raw_payload,
        )

    def fetch_camera_snapshot(self) -> CameraFrame | None:
        """Fetch a camera snapshot from explicit ``camera_url`` or ``/api/v1/cameras/snap``."""
        if self._camera_url:
            return fetch_camera_url(
                self._camera_url,
                timeout_s=self._timeout_s,
                transport=self._transport,
            )
        response = self._request("GET", "/api/v1/cameras/snap", allow_statuses=(204, 404))
        if response.status_code in (204, 404) or not response.content:
            return None
        content_type = normalize_camera_content_type(response.headers.get("content-type"))
        return CameraFrame(content=response.content, content_type=content_type)

    def upload_gcode(
        self,
        filename: str,
        gcode: bytes,
        *,
        start_print: bool = False,
    ) -> UploadResult:
        """Upload a G-code file to PrusaLink storage via ``PUT /api/v1/files/{storage}/{name}``."""
        safe_name = sanitize_filename(filename)
        encoded_name = quote(safe_name, safe="")
        upload_timeout = max(self._timeout_s, 300.0, len(gcode) / 10_000.0 + 30.0)
        response = self._request(
            "PUT",
            f"/api/v1/files/{self._storage}/{encoded_name}",
            content=gcode,
            headers={
                "Content-Type": "application/octet-stream",
                "Print-After-Upload": "?1" if start_print else "?0",
                "Overwrite": "?1",
            },
            timeout=upload_timeout,
        )
        return UploadResult(
            remote_path=f"/{self._storage}/{safe_name}",
            started=start_print,
            raw=_safe_json_dict(response),
        )

    def send_command(
        self,
        command_type: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Dispatch a normalized PrintHive command to PrusaLink."""
        action = normalize_command(command_type)
        raw_cmd = (command_type or "").strip().lower()
        data = payload or {}

        if action == "start":
            if "gcode" in data and "filename" in data:
                gcode_bytes = _decode_gcode(data["gcode"])
                self.upload_gcode(data["filename"], gcode_bytes, start_print=True)
                return

            raw_path = data.get("remote_path") or data.get("file")
            if isinstance(raw_path, str) and raw_path.strip():
                rel_path = raw_path.strip().lstrip("/").removeprefix(f"{self._storage}/")
                if not rel_path or any(part in (".", "..") for part in rel_path.split("/")):
                    raise PrinterCommandError("Invalid remote_path for start command.")
                encoded_path = "/".join(quote(part, safe="") for part in rel_path.split("/"))
                self._request("POST", f"/api/v1/files/{self._storage}/{encoded_path}")
                return

            raise PrinterCommandError(
                "Start command requires gcode + filename or remote_path/file."
            )

        job_id = self._get_active_job_id()

        if action == "pause":
            if job_id is None:
                if raw_cmd == "hold":
                    return
                raise PrinterCommandError("No active print job to pause.")
            self._request("PUT", f"/api/v1/job/{job_id}/pause")
            return

        if action == "resume":
            if job_id is None:
                raise PrinterCommandError("No active print job to resume.")
            self._request("PUT", f"/api/v1/job/{job_id}/resume")
            return

        if action == "cancel":
            if job_id is None:
                if raw_cmd == "offline":
                    return
                raise PrinterCommandError("No active print job to cancel.")
            self._request("DELETE", f"/api/v1/job/{job_id}")

    def close(self) -> None:
        """Close the underlying ``httpx.Client``."""
        self._client.close()
