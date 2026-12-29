"""Prusa Connect cloud API adapter for PrintHive."""

from __future__ import annotations

import base64
import binascii
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlparse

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
    fetch_http_snapshot,
    normalize_camera_content_type,
    normalize_command,
    normalize_filament_name,
    require_str,
    sanitize_filename,
    validate_camera_url,
    validate_http_url,
)

_DEFAULT_BASE_URL = "https://connect.prusa3d.com"
_DEFAULT_TOKEN_URL = "/oauth/token"
_DEFAULT_API_PREFIX = "/api/v2"
_DEFAULT_TIMEOUT_S = 15.0
_TOKEN_REFRESH_MARGIN_S = 30.0
_DEFAULT_TOKEN_TTL_S = 3600.0

_STATE_MAP: dict[str, PrinterState] = {
    "READY": "available",
    "IDLE": "available",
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


def _first_float(*values: Any) -> float | None:
    """Return the first value that converts to a finite float, preserving 0.0."""
    for value in values:
        parsed = as_float(value)
        if parsed is not None:
            return parsed
    return None


def _first_str(*values: Any) -> str | None:
    """Return the first non-empty string value."""
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _normalize_api_prefix(raw: Any) -> str:
    """Normalize an API path prefix to '' or '/segment' without a trailing slash."""
    if raw is None:
        return _DEFAULT_API_PREFIX
    if not isinstance(raw, str):
        raise PrinterConfigError("api_prefix must be a string.")
    cleaned = raw.strip().strip("/")
    return f"/{cleaned}" if cleaned else ""


def _parse_json_dict(response: httpx.Response, *, allow_empty: bool = False) -> dict[str, Any]:
    """Parse an HTTP response body as a JSON object."""
    if allow_empty and not response.content:
        return {}
    try:
        payload = response.json()
    except ValueError as exc:
        raise PrinterUnavailableError("Prusa Connect returned invalid JSON.") from exc
    if not isinstance(payload, dict):
        raise PrinterUnavailableError("Prusa Connect returned unexpected JSON payload.")
    return payload


def _decode_gcode_payload(raw_gcode: Any) -> bytes:
    """Convert raw bytes or a base64-encoded string into G-code bytes."""
    if isinstance(raw_gcode, (bytes, bytearray)):
        return bytes(raw_gcode)
    if isinstance(raw_gcode, str):
        try:
            return base64.b64decode(raw_gcode, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise PrinterCommandError("Invalid base64 gcode payload.") from exc
    raise PrinterCommandError("gcode payload must be bytes or a base64 string.")


class PrusaConnectAdapter(BasePrinterAdapter):
    """Printer adapter for the Prusa Connect cloud REST API."""

    provider: PrinterProvider = "prusa_connect"

    def __init__(
        self,
        *,
        connect_printer_id: str,
        auth_type: str = "oauth2",
        base_url: str = _DEFAULT_BASE_URL,
        token_url: str = _DEFAULT_TOKEN_URL,
        api_prefix: str = _DEFAULT_API_PREFIX,
        client_id: str | None = None,
        client_secret: str | None = None,
        access_token: str | None = None,
        camera_url: str | None = None,
        timeout_s: float = _DEFAULT_TIMEOUT_S,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._connect_printer_id = connect_printer_id.strip()
        if not self._connect_printer_id:
            raise PrinterConfigError("connect_printer_id is required.")

        normalized_auth = auth_type.strip().lower()
        if normalized_auth not in ("oauth2", "bearer"):
            raise PrinterConfigError(f"Unsupported auth_type: {auth_type!r}")
        self._auth_type = normalized_auth

        self._base_url = validate_http_url(base_url.strip().rstrip("/"), "Prusa Connect base_url")
        raw_token_url = token_url.strip() or _DEFAULT_TOKEN_URL
        if raw_token_url.startswith("//"):
            raise PrinterConfigError(
                "Prusa Connect token_url must be a relative path or same-origin URL."
            )
        parsed_token = urlparse(raw_token_url)
        if parsed_token.scheme or parsed_token.netloc:
            validated_token_url = validate_http_url(
                raw_token_url, "Prusa Connect token_url"
            )
            parsed_base = urlparse(self._base_url)
            if (parsed_token.scheme.lower(), parsed_token.netloc.lower()) != (
                parsed_base.scheme.lower(),
                parsed_base.netloc.lower(),
            ):
                raise PrinterConfigError(
                    "Prusa Connect token_url must be same-origin with base_url."
                )
            self._token_url = validated_token_url
        else:
            self._token_url = raw_token_url
        self._api_prefix = _normalize_api_prefix(api_prefix)
        self._camera_url = camera_url
        self._timeout_s = timeout_s
        self._transport = transport
        self._clock = clock

        self._client_id = client_id
        self._client_secret = client_secret
        self._static_token = access_token
        self._cached_token: str | None = None
        self._token_expires_at: float = 0.0

        if self._auth_type == "oauth2":
            if not self._client_id or not self._client_secret:
                raise PrinterConfigError("OAuth2 requires client_id and client_secret.")
        elif not self._static_token:
            raise PrinterConfigError("Bearer auth requires access_token.")

        client_kwargs: dict[str, Any] = {
            "base_url": self._base_url,
            "timeout": self._timeout_s,
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        self._client = httpx.Client(**client_kwargs)

    @classmethod
    def from_spec(
        cls,
        spec: PrinterConnectionSpec,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> PrusaConnectAdapter:
        """Build a ``PrusaConnectAdapter`` from a ``PrinterConnectionSpec``."""
        config = spec.config
        credentials = spec.credentials

        connect_printer_id = require_str(config, "connect_printer_id", "connect_printer_id")

        raw_auth_type = config.get("auth_type")
        if raw_auth_type is None:
            auth_type = "bearer" if "access_token" in credentials else "oauth2"
        elif isinstance(raw_auth_type, str):
            auth_type = raw_auth_type.strip().lower()
        else:
            raise PrinterConfigError(f"Unsupported auth_type: {raw_auth_type!r}")

        if auth_type not in ("oauth2", "bearer"):
            raise PrinterConfigError(f"Unsupported auth_type: {raw_auth_type!r}")

        raw_base_url = config.get("base_url")
        if raw_base_url is None:
            base_url = _DEFAULT_BASE_URL
        elif isinstance(raw_base_url, str) and raw_base_url.strip():
            base_url = raw_base_url.strip().rstrip("/")
        else:
            raise PrinterConfigError("base_url must be a non-empty string.")

        raw_token_url = config.get("token_url")
        if raw_token_url is None:
            token_url = _DEFAULT_TOKEN_URL
        elif isinstance(raw_token_url, str) and raw_token_url.strip():
            token_url = raw_token_url.strip()
        else:
            raise PrinterConfigError("token_url must be a non-empty string.")

        api_prefix = _normalize_api_prefix(config.get("api_prefix"))

        raw_timeout = config.get("timeout_s")
        if raw_timeout is None:
            timeout_s = _DEFAULT_TIMEOUT_S
        else:
            parsed_timeout = as_float(raw_timeout)
            if parsed_timeout is None or parsed_timeout <= 0:
                raise PrinterConfigError("timeout_s must be a positive number.")
            timeout_s = parsed_timeout

        client_id: str | None = None
        client_secret: str | None = None
        access_token: str | None = None
        if auth_type == "oauth2":
            client_id = require_str(credentials, "client_id", "client_id")
            client_secret = require_str(credentials, "client_secret", "client_secret")
        else:
            access_token = require_str(credentials, "access_token", "access_token")

        raw_camera_url = config.get("camera_url")
        camera_url: str | None = None
        if isinstance(raw_camera_url, str) and raw_camera_url.strip():
            camera_url = validate_camera_url(raw_camera_url)
        elif raw_camera_url is not None and not isinstance(raw_camera_url, str):
            raise PrinterConfigError("camera_url must be a string.")

        return cls(
            connect_printer_id=connect_printer_id,
            auth_type=auth_type,
            base_url=base_url,
            token_url=token_url,
            api_prefix=api_prefix,
            client_id=client_id,
            client_secret=client_secret,
            access_token=access_token,
            camera_url=camera_url,
            timeout_s=timeout_s,
            transport=transport,
        )

    def close(self) -> None:
        """Close the underlying HTTP client."""
        self._client.close()

    def _printer_path(self, suffix: str = "") -> str:
        """Build an API path rooted at ``{api_prefix}/printers/{connect_printer_id}``."""
        printer_id = quote(self._connect_printer_id, safe="")
        return f"{self._api_prefix}/printers/{printer_id}{suffix}"

    def _fetch_oauth_token(self) -> str:
        """Request a fresh OAuth2 client-credentials token and update the cache."""
        assert self._client_id is not None and self._client_secret is not None
        try:
            response = self._client.post(
                self._token_url,
                data={"grant_type": "client_credentials"},
                auth=(self._client_id, self._client_secret),
            )
        except httpx.TransportError as exc:
            raise PrinterUnavailableError(
                f"Unable to reach Prusa Connect token endpoint: {exc}"
            ) from exc

        if response.status_code in (401, 403):
            raise PrinterAuthError("Prusa Connect rejected OAuth2 client credentials.")
        if response.status_code >= 500:
            raise PrinterUnavailableError(
                f"Prusa Connect token endpoint error ({response.status_code})."
            )
        if response.status_code >= 400:
            raise PrinterAuthError(
                f"Prusa Connect token request failed ({response.status_code})."
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise PrinterAuthError("Prusa Connect token response was not valid JSON.") from exc

        if not isinstance(data, dict):
            raise PrinterAuthError("Prusa Connect token response had unexpected format.")

        token = data.get("access_token")
        if not isinstance(token, str) or not token.strip():
            raise PrinterAuthError("Prusa Connect token response missing access_token.")

        expires_in = as_float(data.get("expires_in"))
        ttl = expires_in if expires_in is not None else _DEFAULT_TOKEN_TTL_S
        self._cached_token = token.strip()
        self._token_expires_at = self._clock() + max(0.0, ttl)
        return self._cached_token

    def _get_access_token(self, *, force_refresh: bool = False) -> str:
        """Return a valid Bearer token for API requests."""
        if self._auth_type == "bearer":
            assert self._static_token is not None
            return self._static_token

        if (
            not force_refresh
            and self._cached_token is not None
            and self._clock() < (self._token_expires_at - _TOKEN_REFRESH_MARGIN_S)
        ):
            return self._cached_token

        return self._fetch_oauth_token()

    def _send_once(
        self,
        method: str,
        path: str,
        token: str,
        headers: dict[str, str] | None,
        kwargs: dict[str, Any],
    ) -> httpx.Response:
        """Execute a single authenticated HTTP request."""
        merged_headers = dict(headers) if headers else {}
        merged_headers["Authorization"] = f"Bearer {token}"
        try:
            return self._client.request(method, path, headers=merged_headers, **kwargs)
        except httpx.TransportError as exc:
            raise PrinterUnavailableError(f"Prusa Connect request failed: {exc}") from exc

    def _request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        allow_not_found_or_conflict: bool = False,
        allow_statuses: tuple[int, ...] = (),
        **kwargs: Any,
    ) -> httpx.Response:
        """Send an authenticated API request with OAuth2 401 refresh-and-retry."""
        token = self._get_access_token()
        response = self._send_once(method, path, token, headers, kwargs)

        if response.status_code == 401 and self._auth_type == "oauth2":
            self._cached_token = None
            self._token_expires_at = 0.0
            token = self._get_access_token(force_refresh=True)
            response = self._send_once(method, path, token, headers, kwargs)

        if response.status_code in (401, 403):
            raise PrinterAuthError(
                f"Prusa Connect authentication failed ({response.status_code})."
            )
        if response.status_code >= 500:
            raise PrinterUnavailableError(
                f"Prusa Connect upstream error ({response.status_code})."
            )
        if response.status_code in allow_statuses:
            return response
        if allow_not_found_or_conflict and response.status_code in (404, 409):
            return response
        if response.status_code >= 400:
            raise PrinterCommandError(
                f"Prusa Connect rejected request ({response.status_code}): {response.text}"
            )
        return response

    def fetch_telemetry(self) -> Telemetry:
        """Fetch and normalize current printer telemetry from Prusa Connect."""
        response = self._request("GET", self._printer_path())
        data = _parse_json_dict(response)

        raw_state = _first_str(data.get("state"), dig(data, "telemetry", "state"))
        state: PrinterState = _STATE_MAP.get(raw_state.upper(), "offline") if raw_state else "offline"

        nozzle_c = _first_float(
            dig(data, "telemetry", "temperatures", "nozzle"),
            dig(data, "telemetry", "temp_nozzle"),
            data.get("temp_nozzle"),
        )
        bed_c = _first_float(
            dig(data, "telemetry", "temperatures", "bed"),
            dig(data, "telemetry", "temp_bed"),
            data.get("temp_bed"),
        )
        nozzle_target_c = _first_float(
            dig(data, "telemetry", "target_nozzle"),
            data.get("target_nozzle"),
        )
        bed_target_c = _first_float(
            dig(data, "telemetry", "target_bed"),
            data.get("target_bed"),
        )

        progress_pct = clamp_progress(dig(data, "job", "progress"))
        time_remaining_s = as_float(dig(data, "job", "time_remaining"))
        time_elapsed_s = as_float(dig(data, "job", "time_printing"))
        current_file = _first_str(
            dig(data, "job", "file", "name"),
            dig(data, "job", "path"),
        )

        loaded_material = (
            normalize_filament_name(dig(data, "telemetry", "material"))
            or normalize_filament_name(data.get("material"))
            or normalize_filament_name(dig(data, "telemetry", "filament"))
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
            raw=data,
        )

    def fetch_camera_snapshot(self) -> CameraFrame | None:
        """Fetch a camera snapshot from explicit ``camera_url`` or Prusa Connect."""
        if self._camera_url:
            return fetch_camera_url(
                self._camera_url,
                timeout_s=self._timeout_s,
                transport=self._transport,
            )
        response = self._request(
            "GET",
            self._printer_path("/camera/snap"),
            allow_statuses=(204, 404),
        )
        if response.status_code in (204, 404) or not response.content:
            return None
        content_type = (
            response.headers.get("content-type") or "image/jpeg"
        ).split(";", 1)[0].strip().lower()
        if "json" in content_type:
            payload = _parse_json_dict(response, allow_empty=True)
            snap_url = _first_str(payload.get("url"), payload.get("snapshot_url"))
            if snap_url:
                validated_snap_url = validate_camera_url(snap_url)
                return fetch_http_snapshot(
                    validated_snap_url,
                    timeout_s=self._timeout_s,
                    transport=self._transport,
                )
            return None
        normalized = normalize_camera_content_type(content_type)
        return CameraFrame(content=response.content, content_type=normalized)

    def upload_gcode(
        self,
        filename: str,
        gcode: bytes,
        *,
        start_print: bool = False,
    ) -> UploadResult:
        """Upload a G-code file to Prusa Connect and optionally start printing."""
        safe_name = sanitize_filename(filename)
        encoded_name = quote(safe_name, safe="")
        upload_timeout = max(120.0, self._timeout_s, len(gcode) / (256 * 1024) + 30.0)
        response = self._request(
            "PUT",
            self._printer_path(f"/files/{encoded_name}"),
            content=gcode,
            headers={
                "Content-Type": "application/octet-stream",
                "Print-After-Upload": "?1" if start_print else "?0",
            },
            timeout=upload_timeout,
        )
        raw = _parse_json_dict(response, allow_empty=True)
        return UploadResult(remote_path=safe_name, started=start_print, raw=raw)

    def send_command(
        self,
        command_type: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Send a normalized print control command to Prusa Connect."""
        action = normalize_command(command_type)
        raw_cmd = (command_type or "").strip().lower()
        body = payload or {}

        if action == "start":
            if "gcode" in body and "filename" in body:
                filename = body.get("filename")
                if not isinstance(filename, str):
                    raise PrinterCommandError("filename must be a string.")
                gcode_bytes = _decode_gcode_payload(body["gcode"])
                self.upload_gcode(filename, gcode_bytes, start_print=True)
                return

            target = _first_str(
                body.get("file"),
                body.get("gcode_url"),
                body.get("remote_path"),
            )
            if not target:
                raise PrinterCommandError(
                    "Start command requires gcode+filename or file/gcode_url/remote_path."
                )
            self._request(
                "POST",
                self._printer_path("/job"),
                json={"action": "start", "file": target},
            )
            return

        allow_noop = (action == "pause" and raw_cmd == "hold") or (
            action == "cancel" and raw_cmd == "offline"
        )
        self._request(
            "POST",
            self._printer_path("/job"),
            json={"action": action},
            allow_not_found_or_conflict=allow_noop,
        )
