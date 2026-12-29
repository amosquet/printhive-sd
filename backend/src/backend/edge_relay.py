"""Local edge relay daemon for proxying cloud control-plane calls to LAN printers."""

from __future__ import annotations

import argparse
import base64
import binascii
import hmac
import os
from collections.abc import Sequence
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from .db import open_db
from .printer_gateway import load_connection_spec
from .printers import (
    PrinterAuthError,
    PrinterCommandError,
    PrinterConfigError,
    PrinterConnectionSpec,
    PrinterUnavailableError,
    build_adapter,
    fetch_camera_url,
)

app = FastAPI(title="PrintHive edge relay")

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
_MAX_UPLOAD_B64_CHARS = ((MAX_UPLOAD_BYTES + 2) // 3) * 4 + 4
_MAX_UPLOAD_REQUEST_BYTES = _MAX_UPLOAD_B64_CHARS + 65536


class _NotConfiguredError(RuntimeError):
    """Raised when a requested printer connection is missing or disabled."""


class RelayCommandRequest(BaseModel):
    """Request body for ``POST /relay/printers/{printer_id}/commands``."""

    command_type: str
    payload: dict[str, Any] = Field(default_factory=dict)


class RelayUploadRequest(BaseModel):
    """Request body for ``POST /relay/printers/{printer_id}/upload``."""

    filename: str
    gcode_b64: str
    start_print: bool = False


def _error_response(status_code: int, detail: str, error_code: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"detail": detail, "error_code": error_code},
    )


@app.exception_handler(_NotConfiguredError)
async def _handle_not_configured(
    _request: Request, exc: _NotConfiguredError
) -> JSONResponse:
    return _error_response(404, str(exc), "not_configured")


@app.exception_handler(PrinterConfigError)
async def _handle_config_error(
    _request: Request, exc: PrinterConfigError
) -> JSONResponse:
    return _error_response(400, str(exc), "config_error")


@app.exception_handler(PrinterAuthError)
async def _handle_auth_error(
    _request: Request, exc: PrinterAuthError
) -> JSONResponse:
    return _error_response(502, str(exc), "auth_failed")


@app.exception_handler(PrinterUnavailableError)
async def _handle_unavailable_error(
    _request: Request, exc: PrinterUnavailableError
) -> JSONResponse:
    return _error_response(502, str(exc), "unavailable")


@app.exception_handler(PrinterCommandError)
async def _handle_command_error(
    _request: Request, exc: PrinterCommandError
) -> JSONResponse:
    return _error_response(422, str(exc), "command_error")


def _db_config() -> tuple[str, str | None]:
    url = (
        os.environ.get("TURSO_DATABASE_URL")
        or os.environ.get("DATABASE_URL")
        or "file:./local.db"
    ).strip() or "file:./local.db"
    auth_token = (os.environ.get("TURSO_AUTH_TOKEN") or "").strip() or None
    return url, auth_token


def _require_bearer_auth(
    authorization: str | None = Header(default=None),
) -> None:
    expected = (os.environ.get("EDGE_RELAY_TOKEN") or "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="EDGE_RELAY_TOKEN is not configured.",
        )
    if not authorization:
        raise HTTPException(
            status_code=401,
            detail="Missing Authorization bearer token.",
        )
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or not hmac.compare_digest(token, expected):
        raise HTTPException(
            status_code=401,
            detail="Invalid bearer token.",
        )


def _load_enabled_spec(printer_id: str) -> PrinterConnectionSpec:
    db_url, auth_token = _db_config()
    spec = load_connection_spec(printer_id, db_url, auth_token=auth_token)
    if spec is None:
        raise _NotConfiguredError(
            f"Printer connection {printer_id!r} is not configured or disabled."
        )
    return spec


def _decode_b64(encoded: str) -> bytes:
    if not isinstance(encoded, str):
        raise PrinterCommandError("gcode_b64 must be a base64-encoded string.")
    if len(encoded) > _MAX_UPLOAD_B64_CHARS:
        raise HTTPException(
            status_code=413,
            detail="Uploaded G-code exceeds the 50 MiB limit.",
        )
    try:
        decoded = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise PrinterCommandError(f"Invalid base64 in gcode_b64: {exc}") from exc
    if len(decoded) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Uploaded G-code exceeds the 50 MiB limit.",
        )
    return decoded


@app.get("/health", dependencies=[Depends(_require_bearer_auth)])
def health() -> dict[str, str]:
    """Liveness check for the edge relay daemon."""
    return {"status": "ok"}


@app.get(
    "/relay/printers/{printer_id}/telemetry",
    dependencies=[Depends(_require_bearer_auth)],
)
def relay_telemetry(printer_id: str) -> dict[str, Any]:
    """Fetch normalized telemetry from a printer via its direct adapter."""
    spec = _load_enabled_spec(printer_id)
    adapter = build_adapter(spec)
    try:
        telemetry = adapter.fetch_telemetry()
    finally:
        adapter.close()
    return telemetry.to_wire_dict()


@app.post(
    "/relay/printers/{printer_id}/commands",
    dependencies=[Depends(_require_bearer_auth)],
)
def relay_command(printer_id: str, body: RelayCommandRequest) -> dict[str, bool]:
    """Forward a control command (and optional base64 G-code) to a printer."""
    spec = _load_enabled_spec(printer_id)
    payload = dict(body.payload)
    if "gcode_b64" in payload and payload["gcode_b64"] is not None:
        gcode_b64 = payload.pop("gcode_b64")
        payload["gcode"] = _decode_b64(gcode_b64)

    adapter = build_adapter(spec)
    try:
        adapter.send_command(body.command_type, payload)
    finally:
        adapter.close()
    return {"ok": True}


def _check_upload_content_length(request: Request) -> None:
    raw_len = request.headers.get("content-length")
    if raw_len is None:
        return
    try:
        content_length = int(raw_len.strip())
    except ValueError:
        return
    if content_length > _MAX_UPLOAD_REQUEST_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Uploaded G-code exceeds the 50 MiB limit.",
        )


@app.post(
    "/relay/printers/{printer_id}/upload",
    dependencies=[
        Depends(_require_bearer_auth),
        Depends(_check_upload_content_length),
    ],
)
def relay_upload(printer_id: str, body: RelayUploadRequest) -> dict[str, Any]:
    """Decode base64 G-code and upload it to a printer via its direct adapter."""
    spec = _load_enabled_spec(printer_id)
    gcode_bytes = _decode_b64(body.gcode_b64)

    adapter = build_adapter(spec)
    try:
        result = adapter.upload_gcode(
            body.filename, gcode_bytes, start_print=body.start_print
        )
    finally:
        adapter.close()
    return result.to_wire_dict()


@app.get(
    "/relay/printers/{printer_id}/camera/snapshot",
    dependencies=[Depends(_require_bearer_auth)],
)
def relay_camera_snapshot(printer_id: str) -> Response:
    """Fetch a single camera frame locally from ``printers.camera_stream_url`` or the printer adapter."""
    spec = _load_enabled_spec(printer_id)
    db_url, auth_token = _db_config()
    with open_db(db_url, auth_token=auth_token) as db:
        row = db.execute(
            "SELECT camera_stream_url FROM printers WHERE id = ?",
            (printer_id,),
        ).fetchone()
    camera_url = (row[0] or "").strip() if row and isinstance(row[0], str) else ""
    if camera_url:
        frame = fetch_camera_url(camera_url)
    else:
        adapter = build_adapter(spec)
        try:
            frame = adapter.fetch_camera_snapshot()
        finally:
            adapter.close()
    if frame is None:
        return Response(status_code=204)
    from .printers.base import ALLOWED_CAMERA_CONTENT_TYPES

    safe_type = (
        frame.content_type
        if frame.content_type in ALLOWED_CAMERA_CONTENT_TYPES
        else "application/octet-stream"
    )
    return Response(
        content=frame.content,
        media_type=safe_type,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entrypoint for running the PrintHive edge relay with uvicorn."""
    parser = argparse.ArgumentParser(description="Run the PrintHive edge relay daemon.")
    parser.add_argument(
        "--host",
        default=os.environ.get("EDGE_NODE_HOST", "127.0.0.1"),
        help="Bind address (default: EDGE_NODE_HOST or 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("EDGE_NODE_PORT", "9700")),
        help="Bind port (default: EDGE_NODE_PORT or 9700)",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
