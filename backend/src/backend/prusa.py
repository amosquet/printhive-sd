"""Prusa printer clients for the edge relay.

Each printer with a row in ``printer_connections`` is reached in one of two modes:

- ``link``    — PrusaLink local API straight on the LAN
                (``http://<printer-host>:<port>/api/v1/...``), authenticated with an
                API key (``Authorization: Bearer <key>``) or username/password
                (HTTP Digest). Used when the edge node is hosted locally next to
                the printers.
- ``connect`` — Prusa Connect cloud API (``https://connect.prusa3d.com/api/v2/...``),
                authenticated with an OAuth2 client-credentials token for the
                printer's Connect account. Used when the edge node runs in the cloud
                or the printer is only reachable through Connect.

Both clients expose the same small surface: ``fetch_telemetry()`` and
``send_command()``, normalised to PrintHive's printer state vocabulary.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import httpx

CONNECT_BASE_URL = "https://connect.prusa3d.com"
CONNECT_TOKEN_PATH = "/oauth/token"
LINK_API_PREFIX = "/api/v1"

PrinterMode = Literal["link", "connect"]
LinkAuthType = Literal["api_key", "password"]

# PrintHive state vocabulary (matches the printers.status enum / EdgeTelemetryRequest).
STATE_MAP_LINK = {
    "operational": "available",
    "printing": "printing",
    "paused": "held",
    "cancelling": "held",
    "error": "error",
    "offline": "offline",
}
STATE_MAP_CONNECT = {
    "READY": "available",
    "PRINTING": "printing",
    "PAUSED": "held",
    "ERROR": "error",
    "OFFLINE": "offline",
    "BUSY": "held",
}


class PrusaAuthError(RuntimeError):
    """Raised when a Prusa endpoint rejects our credentials."""


class PrusaUnavailable(RuntimeError):
    """Raised when the printer / Connect API cannot be reached."""


@dataclass
class Telemetry:
    state: str
    progress_pct: float | None
    nozzle_c: float | None
    bed_c: float | None
    current_plate_id: str | None
    raw: dict[str, Any]


class PrusaClient(Protocol):
    mode: PrinterMode

    def fetch_telemetry(self) -> Telemetry: ...

    def send_command(self, command_type: str, payload: dict[str, Any]) -> None: ...


def _dig(data: dict[str, Any], *path: str) -> Any:
    node: Any = data
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


class _BearerAuth(httpx.Auth):
    """Static bearer token (older httpx lacks httpx.BearerAuth)."""

    def __init__(self, token: str) -> None:
        self._token = token

    def auth_flow(self, request: httpx.Request):
        request.headers["Authorization"] = f"Bearer {self._token}"
        yield request


class PrusaLinkClient:
    """Direct LAN connection to a printer's PrusaLink local API."""

    mode: PrinterMode = "link"

    def __init__(
        self,
        base_url: str,
        auth_type: LinkAuthType = "api_key",
        api_key: str | None = None,
        username: str | None = None,
        password: str | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.auth_type = auth_type
        self.api_key = api_key
        self.username = username
        self.password = password
        self._client = httpx.Client(
            base_url=self.base_url, timeout=timeout, transport=transport
        )

    def _auth(self) -> httpx.Auth | None:
        if self.auth_type == "api_key":
            if not self.api_key:
                raise PrusaAuthError("PrusaLink API key is not configured.")
            return _BearerAuth(self.api_key)
        if not self.username or self.password is None:
            raise PrusaAuthError("PrusaLink username/password is not configured.")
        return httpx.DigestAuth(self.username, self.password)

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        target = path if path == LINK_API_PREFIX or path.startswith(f"{LINK_API_PREFIX}/") else f"{LINK_API_PREFIX}{path}"
        try:
            response = self._client.request(method, target, auth=self._auth(), **kwargs)
        except httpx.TransportError as error:
            raise PrusaUnavailable(f"PrusaLink at {self.base_url} unreachable: {error}") from error
        if response.status_code in (401, 403):
            raise PrusaAuthError(f"PrusaLink rejected credentials ({response.status_code}).")
        if response.status_code == 404:
            raise PrusaUnavailable(f"PrusaLink endpoint {path} not found.")
        response.raise_for_status()
        return response

    def fetch_telemetry(self) -> Telemetry:
        printer = self._request("GET", "/printer").json()
        job = self._request("GET", "/job").json()
        state_raw = str(printer.get("state", "offline")).lower()
        job_state = str(job.get("state", "")).lower()
        if state_raw in ("operational",) and job_state in ("printing", "paused"):
            state = "printing" if job_state == "printing" else "held"
        else:
            state = STATE_MAP_LINK.get(state_raw, "available" if state_raw == "operational" else "offline")
        temps = printer.get("temperature") or {}
        nozzle = temps.get("nozzle") or {}
        bed = temps.get("bed") or {}
        progress = job.get("progress")
        return Telemetry(
            state=state,
            progress_pct=float(progress) if isinstance(progress, (int, float)) else None,
            nozzle_c=float(nozzle.get("actual")) if isinstance(nozzle.get("actual"), (int, float)) else None,
            bed_c=float(bed.get("actual")) if isinstance(bed.get("actual"), (int, float)) else None,
            current_plate_id=None,
            raw={"printer": printer, "job": job},
        )

    def send_command(self, command_type: str, payload: dict[str, Any]) -> None:
        if command_type in ("start_next", "start"):
            gcode = payload.get("gcode_url") or payload.get("file")
            if not gcode:
                raise ValueError("start command requires a gcode_url payload.")
            self._request("POST", "/job", json={"command": "start", "file": gcode})
        elif command_type == "pause":
            self._request("POST", "/job", json={"command": "pause"})
        elif command_type == "resume":
            self._request("POST", "/job", json={"command": "resume"})
        elif command_type in ("cancel", "offline"):
            self._request("POST", "/job", json={"command": "cancel"})
        else:
            raise ValueError(f"Unsupported PrusaLink command: {command_type}")

    def close(self) -> None:
        self._client.close()


class PrusaConnectClient:
    """Cloud connection through Prusa Connect (OAuth2 client credentials)."""

    mode: PrinterMode = "connect"

    def __init__(
        self,
        connect_printer_id: str,
        client_id: str,
        client_secret: str,
        base_url: str = CONNECT_BASE_URL,
        token_path: str = CONNECT_TOKEN_PATH,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 15.0,
    ) -> None:
        if not connect_printer_id:
            raise PrusaAuthError("Connect printer id is not configured.")
        self.connect_printer_id = connect_printer_id
        self.base_url = base_url.rstrip("/")
        self.token_path = token_path
        self._client_id = client_id
        self._client_secret = client_secret
        self._client = httpx.Client(base_url=self.base_url, timeout=timeout, transport=transport)
        self._token: str | None = None
        self._token_expiry = 0.0

    def _access_token(self) -> str:
        if self._token and time.time() < self._token_expiry - 30:
            return self._token
        try:
            response = self._client.post(
                self.token_path,
                data={"grant_type": "client_credentials"},
                auth=(self._client_id, self._client_secret),
            )
        except httpx.TransportError as error:
            raise PrusaUnavailable(f"Prusa Connect token endpoint unreachable: {error}") from error
        if response.status_code in (401, 403):
            raise PrusaAuthError("Prusa Connect rejected the client credentials.")
        response.raise_for_status()
        body = response.json()
        token = body.get("access_token")
        if not token:
            raise PrusaAuthError("Prusa Connect did not return an access token.")
        self._token = token
        self._token_expiry = time.time() + float(body.get("expires_in", 3600))
        return token

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = self._client.request(
                method, path, headers={"Authorization": f"Bearer {self._access_token()}"}, **kwargs
            )
        except httpx.TransportError as error:
            raise PrusaUnavailable(f"Prusa Connect unreachable: {error}") from error
        if response.status_code in (401, 403):
            self._token = None  # force re-auth on next call
            raise PrusaAuthError(f"Prusa Connect rejected the access token ({response.status_code}).")
        response.raise_for_status()
        return response

    def fetch_telemetry(self) -> Telemetry:
        data = self._request("GET", f"/api/v2/printers/{self.connect_printer_id}").json()
        state_raw = str(data.get("state", "OFFLINE")).upper()
        progress = _dig(data, "job", "progress")
        return Telemetry(
            state=STATE_MAP_CONNECT.get(state_raw, "offline"),
            progress_pct=float(progress) if isinstance(progress, (int, float)) else None,
            nozzle_c=_as_float(_dig(data, "telemetry", "temperatures", "nozzle")),
            bed_c=_as_float(_dig(data, "telemetry", "temperatures", "bed")),
            current_plate_id=None,
            raw=data,
        )

    def send_command(self, command_type: str, payload: dict[str, Any]) -> None:
        if command_type in ("start_next", "start"):
            gcode = payload.get("gcode_url") or payload.get("file")
            if not gcode:
                raise ValueError("start command requires a gcode_url payload.")
            self._request("POST", f"/api/v2/printers/{self.connect_printer_id}/job", json={"action": "start", "file": gcode})
        elif command_type == "pause":
            self._request("POST", f"/api/v2/printers/{self.connect_printer_id}/job", json={"action": "pause"})
        elif command_type == "resume":
            self._request("POST", f"/api/v2/printers/{self.connect_printer_id}/job", json={"action": "resume"})
        elif command_type in ("cancel", "offline"):
            self._request("POST", f"/api/v2/printers/{self.connect_printer_id}/job", json={"action": "cancel"})
        else:
            raise ValueError(f"Unsupported Prusa Connect command: {command_type}")

    def close(self) -> None:
        self._client.close()


def _as_float(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def build_client(conn: dict[str, Any], transport: httpx.BaseTransport | None = None) -> PrusaClient:
    """Build the right Prusa client from a ``printer_connections`` row."""
    mode = conn.get("mode")
    if mode == "link":
        if not conn.get("base_url"):
            raise PrusaAuthError("PrusaLink base_url is not configured.")
        return PrusaLinkClient(
            base_url=str(conn["base_url"]),
            auth_type=conn.get("auth_type") or "api_key",
            api_key=conn.get("api_key"),
            username=conn.get("username"),
            password=conn.get("password"),
            transport=transport,
        )
    if mode == "connect":
        return PrusaConnectClient(
            connect_printer_id=str(conn.get("connect_printer_id") or ""),
            client_id=str(conn.get("connect_client_id") or ""),
            client_secret=str(conn.get("connect_client_secret") or ""),
            base_url=str(conn.get("base_url") or CONNECT_BASE_URL),
            token_path=str(conn.get("connect_token_url") or CONNECT_TOKEN_PATH),
            transport=transport,
        )
    raise ValueError(f"Unknown printer connection mode: {mode!r}")
