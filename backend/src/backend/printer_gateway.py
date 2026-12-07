"""Printer gateway: the backend's single point of contact with physical printers.

All printer communication flows through here — the backend is the control plane:

- ``connect`` mode: the backend calls the Prusa Connect cloud API directly with
  the printer's OAuth2 client credentials. No edge node needed.
- ``link`` mode: the printer is on a LAN the backend cannot reach, so the backend
  forwards through the edge node — a thin relay daemon (``edge_relay.py``) that
  runs locally (or in the cloud) and proxies to the printer's local PrusaLink
  API. The edge node holds no PrintHive logic beyond authenticated forwarding.

Telemetry is pulled by the backend (``refresh_printer``) and stored on the
``printers`` row, which is what the operator dashboard reads.
"""

from __future__ import annotations

import logging
import os
from typing import Any

import httpx

from .db import open_db
from .prusa import PrusaAuthError, PrusaClient, PrusaUnavailable, build_client

LOG = logging.getLogger("printhive.printer_gateway")

DEFAULT_EDGE_NODE_URL = "http://127.0.0.1:9700"


def edge_node_url() -> str:
    return os.environ.get("EDGE_NODE_URL", DEFAULT_EDGE_NODE_URL).rstrip("/")


def edge_relay_token() -> str:
    return os.environ.get("EDGE_RELAY_TOKEN", "")


class _TunnelClient:
    """PrusaClient facade that reaches a LAN printer through the edge node tunnel."""

    mode = "link"

    def __init__(self, printer_id: str, transport: httpx.BaseTransport | None = None) -> None:
        self.printer_id = printer_id
        self._transport = transport

    def _forward(self, method: str, api_path: str, **kwargs: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {edge_relay_token()}"}
        try:
            with httpx.Client(base_url=edge_node_url(), timeout=15.0, transport=self._transport) as http:
                response = http.request(method, f"/tunnel/{self.printer_id}{api_path}", headers=headers, **kwargs)
        except httpx.TransportError as error:
            raise PrusaUnavailable(f"Edge tunnel unreachable: {error}") from error
        if response.status_code in (401, 403):
            raise PrusaAuthError(f"Edge tunnel rejected credentials ({response.status_code}).")
        response.raise_for_status()
        return response

    def fetch_telemetry(self):
        from .prusa import LINK_API_PREFIX, STATE_MAP_LINK, Telemetry

        printer = self._forward("GET", f"{LINK_API_PREFIX}/printer").json()
        job = self._forward("GET", f"{LINK_API_PREFIX}/job").json()
        state_raw = str(printer.get("state", "offline")).lower()
        job_state = str(job.get("state", "")).lower()
        if state_raw == "operational" and job_state in ("printing", "paused"):
            state = "printing" if job_state == "printing" else "held"
        else:
            state = STATE_MAP_LINK.get(state_raw, "available" if state_raw == "operational" else "offline")
        temps = printer.get("temperature") or {}
        progress = job.get("progress")

        def _f(node: dict[str, Any], key: str) -> float | None:
            value = (node.get(key) or {}).get("actual")
            return float(value) if isinstance(value, (int, float)) else None

        return Telemetry(
            state=state,
            progress_pct=float(progress) if isinstance(progress, (int, float)) else None,
            nozzle_c=_f(temps, "nozzle"),
            bed_c=_f(temps, "bed"),
            current_plate_id=None,
            raw={"printer": printer, "job": job},
        )

    def send_command(self, command_type: str, payload: dict[str, Any]) -> None:
        from .prusa import LINK_API_PREFIX

        mapping = {"start_next": "start", "start": "start", "pause": "pause", "resume": "resume", "cancel": "cancel", "offline": "cancel"}
        if command_type not in mapping:
            raise ValueError(f"Unsupported command: {command_type}")
        body: dict[str, Any] = {"command": mapping[command_type]}
        if mapping[command_type] == "start":
            gcode = payload.get("gcode_url") or payload.get("file")
            if not gcode:
                raise ValueError("start command requires a gcode_url payload.")
            body["file"] = gcode
        response = self._forward("POST", f"{LINK_API_PREFIX}/job", json=body)
        response.raise_for_status()

    def close(self) -> None:
        pass


def get_client_for_printer(printer_id: str, db_url: str, auth_token: str | None = None, transport: httpx.BaseTransport | None = None) -> PrusaClient | _TunnelClient:
    """connect -> direct Prusa Connect client; link -> via the edge node tunnel."""
    with open_db(db_url, auth_token=auth_token) as db:
        row = db.execute(
            """SELECT mode, base_url, auth_type, api_key, username, password,
                      connect_printer_id, connect_client_id, connect_client_secret, connect_token_url
               FROM printer_connections WHERE printer_id = ?""",
            (printer_id,),
        ).fetchone()
    if not row:
        raise PrusaUnavailable(f"No connection configured for printer {printer_id}.")
    conn = dict(zip(
        ["mode", "base_url", "auth_type", "api_key", "username", "password",
         "connect_printer_id", "connect_client_id", "connect_client_secret", "connect_token_url"],
        row,
    ))
    if conn["mode"] == "connect":
        return build_client(conn, transport=transport)
    return _TunnelClient(printer_id, transport=transport)


def refresh_printer(printer_id: str, db_url: str, auth_token: str | None = None) -> bool:
    """Pull telemetry from the printer (via Connect or the edge tunnel) and store it."""
    from .operator_api import _utc_iso

    try:
        client = get_client_for_printer(printer_id, db_url, auth_token)
    except (PrusaUnavailable, ValueError) as error:
        LOG.warning("[%s] no usable connection: %s", printer_id, error)
        return False
    try:
        telemetry = client.fetch_telemetry()
    except PrusaAuthError as error:
        LOG.error("[%s] printer auth failed: %s", printer_id, error)
        return False
    except (PrusaUnavailable, httpx.HTTPError) as error:
        LOG.warning("[%s] printer unreachable: %s", printer_id, error)
        return False
    finally:
        client.close()
    now = _utc_iso()
    import json

    normalized = {
        "nozzle_c": telemetry.nozzle_c,
        "bed_c": telemetry.bed_c,
        "progress_pct": telemetry.progress_pct,
        "raw": telemetry.raw,
    }
    with open_db(db_url, auth_token=auth_token) as db:
        db.execute(
            """UPDATE printers
               SET status = ?, relay_connected = 1, last_telemetry_at = ?,
                   telemetry = ?, nozzle_temp_c = ?, bed_temp_c = ?, progress_pct = ?,
                   version = version + 1, updated_at = ?
               WHERE id = ?""",
            (
                telemetry.state,
                now,
                json.dumps(normalized),
                telemetry.nozzle_c,
                telemetry.bed_c,
                telemetry.progress_pct,
                now,
                printer_id,
            ),
        )
    return True
