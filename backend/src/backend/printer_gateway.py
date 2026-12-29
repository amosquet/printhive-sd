"""Printer gateway: DB connection specs, EdgeTunnelAdapter, and control-plane ops."""

from __future__ import annotations

import base64
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from .db import APPROVED_BATCHES_CTE, open_db
from .printers import (
    BambuCameraTransport,
    BambuFtpsTransport,
    BambuMqttTransport,
    BasePrinterAdapter,
    CameraFrame,
    PrinterAdapter,
    PrinterAuthError,
    PrinterCommandError,
    PrinterConfigError,
    PrinterConnectionSpec,
    PrinterError,
    PrinterProvider,
    PrinterTransport,
    PrinterUnavailableError,
    Telemetry,
    UploadResult,
    build_adapter,
    fetch_camera_url,
    normalize_camera_content_type,
    normalize_filament_name,
    redact_url_credentials,
    validate_connection_spec,
)

logger = logging.getLogger(__name__)

DEFAULT_EDGE_NODE_URL = "http://127.0.0.1:9700"

_ERROR_CODE_MAP: dict[str, type[PrinterError]] = {
    "auth_failed": PrinterAuthError,
    "unavailable": PrinterUnavailableError,
    "command_error": PrinterCommandError,
    "config_error": PrinterConfigError,
    "not_configured": PrinterUnavailableError,
}


def edge_node_url() -> str:
    """Return the configured edge relay base URL without a trailing slash."""
    raw = (os.environ.get("EDGE_NODE_URL") or "").strip()
    return (raw or DEFAULT_EDGE_NODE_URL).rstrip("/")


def edge_relay_token() -> str:
    """Return the bearer token used to authenticate against the edge relay."""
    return (os.environ.get("EDGE_RELAY_TOKEN") or "").strip()


def _utc_iso(dt: datetime | None = None) -> str:
    value = (dt or datetime.now(UTC)).astimezone(UTC)
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


class EdgeTunnelAdapter(BasePrinterAdapter):
    """Adapter that proxies printer calls over HTTP to the local edge relay daemon."""

    provider: PrinterProvider

    def __init__(
        self,
        printer_id: str,
        provider: PrinterProvider,
        *,
        base_url: str | None = None,
        token: str | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 20.0,
    ) -> None:
        self.printer_id = printer_id
        self.provider = provider
        self._timeout_s = timeout_s
        self._base_url = (base_url if base_url is not None else edge_node_url()).rstrip("/")
        self._token = token if token is not None else edge_relay_token()
        self._client = httpx.Client(
            base_url=self._base_url,
            timeout=timeout_s,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def _headers(self) -> dict[str, str]:
        if not self._token:
            return {}
        return {"Authorization": f"Bearer {self._token}"}

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> httpx.Response:
        try:
            kwargs: dict[str, Any] = {
                "headers": self._headers(),
                "json": json_body,
            }
            if timeout_s is not None:
                kwargs["timeout"] = timeout_s
            resp = self._client.request(method, path, **kwargs)
        except httpx.TransportError as exc:
            raise PrinterUnavailableError(f"Edge relay unreachable: {exc}") from exc

        if resp.status_code in (401, 403):
            detail = self._extract_error_detail(resp)
            raise PrinterAuthError(
                detail or f"Edge relay authentication failed ({resp.status_code})."
            )

        if resp.status_code >= 400:
            data = self._extract_json_dict(resp)
            detail = str(
                data.get("detail") or resp.text or f"Edge relay HTTP {resp.status_code}"
            )
            error_code = data.get("error_code")
            if isinstance(error_code, str) and error_code in _ERROR_CODE_MAP:
                raise _ERROR_CODE_MAP[error_code](detail)
            if resp.status_code >= 500:
                raise PrinterUnavailableError(detail)
            raise PrinterCommandError(detail)

        return resp

    @staticmethod
    def _extract_json_dict(resp: httpx.Response) -> dict[str, Any]:
        try:
            data = resp.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    @classmethod
    def _extract_error_detail(cls, resp: httpx.Response) -> str:
        data = cls._extract_json_dict(resp)
        detail = data.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
        return resp.text.strip()

    def fetch_telemetry(self) -> Telemetry:
        resp = self._request("GET", f"/relay/printers/{self.printer_id}/telemetry")
        return Telemetry.from_wire_dict(self._extract_json_dict(resp))

    def fetch_camera_snapshot(self) -> CameraFrame | None:
        resp = self._request(
            "GET", f"/relay/printers/{self.printer_id}/camera/snapshot"
        )
        if resp.status_code == 204 or not resp.content:
            return None
        content_type = normalize_camera_content_type(resp.headers.get("content-type"))
        return CameraFrame(content=resp.content, content_type=content_type)

    def send_command(
        self, command_type: str, payload: dict[str, Any] | None = None
    ) -> None:
        wire_payload = dict(payload or {})
        if isinstance(wire_payload.get("gcode"), (bytes, bytearray)):
            raw_gcode = bytes(wire_payload.pop("gcode"))
            wire_payload["gcode_b64"] = base64.b64encode(raw_gcode).decode("ascii")
        self._request(
            "POST",
            f"/relay/printers/{self.printer_id}/commands",
            json_body={"command_type": command_type, "payload": wire_payload},
        )

    def upload_gcode(
        self, filename: str, gcode: bytes, *, start_print: bool = False
    ) -> UploadResult:
        gcode_b64 = base64.b64encode(gcode).decode("ascii")
        upload_timeout = max(120.0, self._timeout_s, len(gcode) / (256 * 1024) + 30.0)
        resp = self._request(
            "POST",
            f"/relay/printers/{self.printer_id}/upload",
            json_body={
                "filename": filename,
                "gcode_b64": gcode_b64,
                "start_print": start_print,
            },
            timeout_s=upload_timeout,
        )
        return UploadResult.from_wire_dict(self._extract_json_dict(resp))


def load_connection_spec(
    printer_id: str,
    db_url: str,
    auth_token: str | None = None,
    *,
    include_disabled: bool = False,
) -> PrinterConnectionSpec | None:
    """Load a ``PrinterConnectionSpec`` from ``printer_connections`` if present."""
    query = (
        "SELECT printer_id, provider, transport, config, credentials, enabled "
        "FROM printer_connections WHERE printer_id = ?"
    )
    if not include_disabled:
        query += " AND enabled = 1"
    with open_db(db_url, auth_token=auth_token) as db:
        row = db.execute(query, (printer_id,)).fetchone()
    if row is None:
        return None
    provider: PrinterProvider = row[1]
    transport: PrinterTransport = row[2]
    return PrinterConnectionSpec(
        printer_id=row[0],
        provider=provider,
        transport=transport,
        config=_parse_json_dict(row[3]),
        credentials=_parse_json_dict(row[4]),
        enabled=bool(row[5]),
    )


def redact_connection_spec(spec: PrinterConnectionSpec) -> dict[str, Any]:
    """Return a safe public representation of a connection spec without secrets."""
    return {
        "printer_id": spec.printer_id,
        "provider": spec.provider,
        "transport": spec.transport,
        "config": {
            key: redact_url_credentials(value)
            if key == "camera_url" and isinstance(value, str)
            else value
            for key, value in spec.config.items()
        },
        "enabled": spec.enabled,
        "has_credentials": bool(spec.credentials),
        "credential_keys": sorted(spec.credentials.keys()),
    }


def upsert_connection_spec(
    spec: PrinterConnectionSpec,
    db_url: str,
    auth_token: str | None = None,
    *,
    preserve_credentials: bool = False,
) -> PrinterConnectionSpec:
    """Validate and insert or update a ``PrinterConnectionSpec`` row."""
    merged = spec
    if preserve_credentials:
        existing = load_connection_spec(
            spec.printer_id,
            db_url,
            auth_token=auth_token,
            include_disabled=True,
        )
        if existing is not None:
            config = dict(spec.config)
            old_camera = existing.config.get("camera_url")
            if isinstance(old_camera, str) and config.get(
                "camera_url"
            ) == redact_url_credentials(old_camera):
                config["camera_url"] = old_camera
            credentials = (
                {**existing.credentials, **spec.credentials}
                if existing.provider == spec.provider
                else spec.credentials
            )
            merged = PrinterConnectionSpec(
                printer_id=spec.printer_id,
                provider=spec.provider,
                transport=spec.transport,
                config=config,
                credentials=credentials,
                enabled=spec.enabled,
            )

    validate_connection_spec(merged)

    now = _utc_iso()
    with open_db(db_url, auth_token=auth_token) as db:
        db.execute(
            """
            INSERT INTO printer_connections
                (printer_id, provider, transport, config, credentials, enabled, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (printer_id) DO UPDATE SET
                provider = excluded.provider,
                transport = excluded.transport,
                config = excluded.config,
                credentials = excluded.credentials,
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
            """,
            (
                merged.printer_id,
                merged.provider,
                merged.transport,
                json.dumps(merged.config),
                json.dumps(merged.credentials),
                1 if merged.enabled else 0,
                now,
            ),
        )
    return merged


def delete_connection_spec(
    printer_id: str, db_url: str, auth_token: str | None = None
) -> bool:
    """Delete a ``printer_connections`` row, returning True if a row was removed."""
    with open_db(db_url, auth_token=auth_token) as db:
        cursor = db.execute(
            "DELETE FROM printer_connections WHERE printer_id = ?",
            (printer_id,),
        )
        return (cursor.rowcount or 0) > 0


def _adapter_from_spec(
    spec: PrinterConnectionSpec,
    *,
    http_transport: httpx.BaseTransport | None = None,
    mqtt_transport: BambuMqttTransport | None = None,
    ftps_transport: BambuFtpsTransport | None = None,
    camera_transport: BambuCameraTransport | None = None,
) -> PrinterAdapter:
    if spec.transport == "edge_tunnel":
        return EdgeTunnelAdapter(
            spec.printer_id,
            spec.provider,
            transport=http_transport,
        )
    return build_adapter(
        spec,
        http_transport=http_transport,
        mqtt_transport=mqtt_transport,
        ftps_transport=ftps_transport,
        camera_transport=camera_transport,
    )


def get_adapter_for_printer(
    printer_id: str,
    db_url: str,
    auth_token: str | None = None,
    *,
    http_transport: httpx.BaseTransport | None = None,
    mqtt_transport: BambuMqttTransport | None = None,
    ftps_transport: BambuFtpsTransport | None = None,
    camera_transport: BambuCameraTransport | None = None,
) -> PrinterAdapter:
    """Resolve and instantiate the adapter for an enabled printer connection."""
    spec = load_connection_spec(printer_id, db_url, auth_token=auth_token)
    if spec is None:
        raise PrinterUnavailableError(
            f"No enabled connection configured for printer {printer_id!r}."
        )
    return _adapter_from_spec(
        spec,
        http_transport=http_transport,
        mqtt_transport=mqtt_transport,
        ftps_transport=ftps_transport,
        camera_transport=camera_transport,
    )


def fetch_printer_camera_snapshot(
    printer_id: str,
    db_url: str,
    auth_token: str | None = None,
    *,
    http_transport: httpx.BaseTransport | None = None,
    mqtt_transport: BambuMqttTransport | None = None,
    ftps_transport: BambuFtpsTransport | None = None,
    camera_transport: BambuCameraTransport | None = None,
) -> CameraFrame | None:
    """Fetch a single camera frame from ``printers.camera_stream_url`` or the printer adapter.

    For ``edge_tunnel`` connections the frame is always routed through the edge
    relay adapter so the cloud backend never dials private LAN camera addresses
    directly.
    """
    spec = load_connection_spec(printer_id, db_url, auth_token=auth_token)
    with open_db(db_url, auth_token=auth_token) as db:
        row = db.execute(
            "SELECT camera_stream_url FROM printers WHERE id = ?",
            (printer_id,),
        ).fetchone()
    camera_url = (row[0] or "").strip() if row and isinstance(row[0], str) else ""
    if camera_url and (spec is None or spec.transport != "edge_tunnel"):
        return fetch_camera_url(camera_url, transport=http_transport)

    if spec is None:
        return None
    adapter = _adapter_from_spec(
        spec,
        http_transport=http_transport,
        mqtt_transport=mqtt_transport,
        ftps_transport=ftps_transport,
        camera_transport=camera_transport,
    )
    try:
        return adapter.fetch_camera_snapshot()
    finally:
        adapter.close()


def refresh_printer(
    printer_id: str,
    db_url: str,
    auth_token: str | None = None,
    *,
    http_transport: httpx.BaseTransport | None = None,
    mqtt_transport: BambuMqttTransport | None = None,
    ftps_transport: BambuFtpsTransport | None = None,
) -> Telemetry | None:
    """Poll telemetry for a printer and persist state + batch transitions to the DB."""
    spec = load_connection_spec(printer_id, db_url, auth_token=auth_token)
    if spec is None:
        return None

    adapter: PrinterAdapter | None = None
    try:
        adapter = _adapter_from_spec(
            spec,
            http_transport=http_transport,
            mqtt_transport=mqtt_transport,
            ftps_transport=ftps_transport,
        )
        telemetry = adapter.fetch_telemetry()
    except PrinterError as exc:
        logger.warning("Printer %s telemetry refresh failed: %s", printer_id, exc)
        now = _utc_iso()
        with open_db(db_url, auth_token=auth_token) as db:
            db.execute(
                "UPDATE printers SET relay_connected = 0, updated_at = ? WHERE id = ?",
                (now, printer_id),
            )
        return None
    finally:
        if adapter is not None:
            adapter.close()

    now_dt = datetime.now(UTC)
    now = _utc_iso(now_dt)
    with open_db(db_url, auth_token=auth_token) as db:
        printer_row = db.execute(
            "SELECT active_batch_id, status FROM printers WHERE id = ?",
            (printer_id,),
        ).fetchone()
        active_batch_id = printer_row[0] if printer_row is not None else None
        prev_printer_status = printer_row[1] if printer_row is not None else None
        active_batch = None
        if active_batch_id:
            active_batch = db.execute(
                """SELECT state, started_at
                   FROM dispatch_batches
                   WHERE id = ? AND printer_id = ?""",
                (active_batch_id, printer_id),
            ).fetchone()

        effective_state = telemetry.state
        if active_batch is not None and telemetry.state == "available":
            batch_state, started_at = active_batch[0], active_batch[1]
            if batch_state == "awaiting_clearance":
                effective_state = "finished_needs_clearing"
            elif batch_state == "printing":
                past_startup = False
                if prev_printer_status == "finished_needs_clearing" or not started_at:
                    past_startup = True
                else:
                    try:
                        started_dt = datetime.fromisoformat(str(started_at)).astimezone(UTC)
                        past_startup = (now_dt - started_dt) >= timedelta(seconds=30)
                    except ValueError:
                        past_startup = True
                if past_startup:
                    effective_state = "finished_needs_clearing"

        db.execute(
            """
            UPDATE printers
            SET status = CASE WHEN status = 'maintenance' OR (status = 'held' AND held = 1)
                              THEN status ELSE ? END,
                relay_connected = 1,
                last_telemetry_at = ?,
                telemetry = ?,
                nozzle_temp_c = ?,
                bed_temp_c = ?,
                progress_pct = ?,
                loaded_material = COALESCE(?, loaded_material),
                loaded_color = COALESCE(?, loaded_color),
                bed_clear = CASE WHEN ? = 'finished_needs_clearing' THEN 0 ELSE bed_clear END,
                version = version + 1,
                updated_at = ?
            WHERE id = ?
            """,
            (
                effective_state,
                now,
                json.dumps(telemetry.to_db_payload()),
                telemetry.nozzle_c,
                telemetry.bed_c,
                telemetry.progress_pct,
                telemetry.loaded_material,
                telemetry.loaded_color,
                effective_state,
                now,
                printer_id,
            ),
        )

        if active_batch_id:
            if effective_state == "printing":
                transitioned = db.execute(
                    """
                    UPDATE dispatch_batches
                    SET state = 'printing',
                        started_at = COALESCE(started_at, ?),
                        version = version + 1,
                        updated_at = ?
                    WHERE id = ?
                      AND printer_id = ?
                      AND state IN ('ready', 'claimed', 'dispatch_pending')
                    RETURNING id
                    """,
                    (now, now, active_batch_id, printer_id),
                ).fetchone()
                if transitioned is not None:
                    from .email_service import enqueue_printing_notifications

                    enqueue_printing_notifications(db, str(active_batch_id), now)
            elif effective_state == "finished_needs_clearing":
                db.execute(
                    """
                    UPDATE dispatch_batches
                    SET state = 'awaiting_clearance',
                        finished_at = COALESCE(finished_at, ?),
                        version = version + 1,
                        updated_at = ?
                    WHERE id = ?
                      AND printer_id = ?
                      AND state IN ('dispatch_pending', 'printing')
                    """,
                    (now, now, active_batch_id, printer_id),
                )
                db.execute(
                    """
                    UPDATE print_submission_parts
                    SET lifecycle_status = 'awaiting_clearance',
                        version = version + 1,
                        updated_at = ?
                    WHERE id IN (
                        SELECT part_id FROM dispatch_batch_items WHERE batch_id = ?
                    )
                      AND lifecycle_status IN ('submitted', 'queued', 'printing')
                    """,
                    (now, active_batch_id),
                )

    return telemetry


def sync_printer_loaded_filament(
    db: Any,
    printer_id: str,
    material: str | None,
    color: str | None,
    now_iso: str,
) -> None:
    """Update ``printers.loaded_material``/``loaded_color`` from a dispatched print when concrete."""
    clean_material = normalize_filament_name(material)
    raw_color = normalize_filament_name(color)
    clean_color = (
        raw_color if raw_color and raw_color.lower() != "random" else None
    )
    if clean_material or clean_color:
        db.execute(
            """UPDATE printers
               SET loaded_material = COALESCE(?, loaded_material),
                   loaded_color = COALESCE(?, loaded_color),
                   updated_at = ?
               WHERE id = ?""",
            (clean_material, clean_color, now_iso, printer_id),
        )


def refresh_all_printers(
    db_url: str, auth_token: str | None = None
) -> dict[str, bool]:
    """Refresh telemetry for every enabled printer connection."""
    with open_db(db_url, auth_token=auth_token) as db:
        rows = db.execute(
            "SELECT printer_id FROM printer_connections WHERE enabled = 1"
        ).fetchall()
    printer_ids = [row[0] for row in rows]
    if not printer_ids:
        return {}
    if len(printer_ids) == 1:
        pid = printer_ids[0]
        return {pid: bool(refresh_printer(pid, db_url, auth_token=auth_token))}

    results: dict[str, bool] = {}
    with ThreadPoolExecutor(max_workers=min(4, len(printer_ids))) as pool:
        futures = {
            pid: pool.submit(refresh_printer, pid, db_url, auth_token)
            for pid in printer_ids
        }
        for pid, fut in futures.items():
            try:
                results[pid] = bool(fut.result())
            except Exception as exc:  # noqa: BLE001
                logger.warning("Printer %s refresh raised unexpectedly: %s", pid, exc)
                results[pid] = False
    return results


def dispatch_command(
    printer_id: str,
    command_type: str,
    payload: dict[str, Any] | None,
    db_url: str,
    auth_token: str | None = None,
    *,
    http_transport: httpx.BaseTransport | None = None,
    mqtt_transport: BambuMqttTransport | None = None,
    ftps_transport: BambuFtpsTransport | None = None,
) -> None:
    """Send a single command to a printer using its configured adapter."""
    adapter = get_adapter_for_printer(
        printer_id,
        db_url,
        auth_token=auth_token,
        http_transport=http_transport,
        mqtt_transport=mqtt_transport,
        ftps_transport=ftps_transport,
    )
    try:
        adapter.send_command(command_type, payload)
    finally:
        adapter.close()


def dispatch_pending_commands(
    printer_id: str,
    db_url: str,
    auth_token: str | None = None,
    *,
    http_transport: httpx.BaseTransport | None = None,
    mqtt_transport: BambuMqttTransport | None = None,
    ftps_transport: BambuFtpsTransport | None = None,
) -> list[dict[str, Any]]:
    """Flush pending ``printer_commands`` rows for ``printer_id`` to its adapter."""
    now_dt = datetime.now(UTC)
    stale_cutoff_dt = now_dt - timedelta(seconds=300)
    with open_db(db_url, auth_token=auth_token) as db:
        sending_rows = db.execute(
            """
            SELECT id, payload
            FROM printer_commands
            WHERE printer_id = ? AND status = 'sending'
            """,
            (printer_id,),
        ).fetchall()
        stale_ids: list[str] = []
        for sending_id, sending_raw_payload in sending_rows:
            sending_payload = _parse_json_dict(sending_raw_payload)
            started_raw = sending_payload.get("sending_started_at")
            if not isinstance(started_raw, str) or not started_raw.strip():
                continue
            try:
                started_dt = datetime.fromisoformat(started_raw)
                if started_dt.tzinfo is None or started_dt.utcoffset() is None:
                    started_dt = started_dt.replace(tzinfo=UTC)
                else:
                    started_dt = started_dt.astimezone(UTC)
            except ValueError:
                continue
            if started_dt < stale_cutoff_dt:
                stale_ids.append(str(sending_id))
        for stale_id in stale_ids:
            db.execute(
                """
                UPDATE printer_commands
                SET status = 'failed'
                WHERE id = ? AND status = 'sending'
                """,
                (stale_id,),
            )
        rows = db.execute(
            APPROVED_BATCHES_CTE
            + """
            SELECT id, batch_id, command_type, payload
            FROM printer_commands
            WHERE printer_id = ? AND status = 'pending'
              AND (lower(trim(command_type)) NOT IN ('dispatch', 'start', 'start_next')
                   OR batch_id IN (SELECT batch_id FROM approved_batch_items))
            ORDER BY created_at
            LIMIT 20
            """,
            (printer_id,),
        ).fetchall()

    results: list[dict[str, Any]] = []
    for cmd_id, batch_id, command_type, raw_payload in rows:
        payload = _parse_json_dict(raw_payload)
        claim_payload = dict(payload)
        claim_payload["sending_started_at"] = _utc_iso()
        # Atomically claim the row so concurrent dispatch-pending calls do not
        # send the same command twice.
        with open_db(db_url, auth_token=auth_token) as db:
            claimed = db.execute(
                "UPDATE printer_commands SET status = 'sending', payload = ? WHERE id = ? AND status = 'pending'",
                (json.dumps(claim_payload), cmd_id),
            )
            if claimed.rowcount != 1:
                continue
        payload.pop("sending_started_at", None)
        if (
            str(command_type or "").strip().lower() in ("dispatch", "start", "start_next")
            and batch_id
            and "gcode" not in payload
        ):
            with open_db(db_url, auth_token=auth_token) as db:
                batch_row = db.execute(
                    "SELECT merged_gcode FROM dispatch_batches WHERE id = ?",
                    (batch_id,),
                ).fetchone()
            merged_gcode = batch_row[0] if batch_row is not None else None
            if merged_gcode:
                payload["gcode"] = bytes(merged_gcode)
                payload.setdefault("filename", f"{batch_id}.gcode")

        try:
            dispatch_command(
                printer_id,
                command_type,
                payload,
                db_url,
                auth_token=auth_token,
                http_transport=http_transport,
                mqtt_transport=mqtt_transport,
                ftps_transport=ftps_transport,
            )
        except PrinterError as exc:
            with open_db(db_url, auth_token=auth_token) as db:
                db.execute(
                    "UPDATE printer_commands SET status = 'failed' WHERE id = ?",
                    (cmd_id,),
                )
            results.append(
                {
                    "id": cmd_id,
                    "command_type": command_type,
                    "status": "failed",
                    "error": str(exc),
                }
            )
        else:
            now = _utc_iso()
            with open_db(db_url, auth_token=auth_token) as db:
                db.execute(
                    """
                    UPDATE printer_commands
                    SET status = 'acknowledged', acknowledged_at = ?
                    WHERE id = ?
                    """,
                    (now, cmd_id),
                )
            results.append(
                {
                    "id": cmd_id,
                    "command_type": command_type,
                    "status": "acknowledged",
                    "error": None,
                }
            )

    return results
