"""Authenticated operator APIs for printer monitoring and safe plate clearance."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from urllib.parse import urlparse
from uuid import UUID, uuid4

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Cookie,
    Depends,
    Header,
    HTTPException,
    Request,
    Response,
)
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .db import APPROVED_BATCHES_CTE, open_db

SESSION_COOKIE = "printhive_operator"
CSRF_COOKIE = "printhive_csrf"
SESSION_HOURS = 8
LOG = logging.getLogger(__name__)

_RATE_LIMIT_LOCK = threading.Lock()
_RATE_LIMIT_BUCKETS: dict[str, deque[float]] = {}


def parse_rate_limit(env_var: str, default: int) -> int:
    """Parse an integer rate-limit env var, falling back to ``default`` if blank or invalid."""
    raw = (os.environ.get(env_var) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def clear_rate_limits() -> None:
    """Reset in-memory rate-limit counters (used in tests)."""
    with _RATE_LIMIT_LOCK:
        _RATE_LIMIT_BUCKETS.clear()


def check_rate_limit(
    request: Request,
    bucket: str,
    limit: int,
    window_seconds: float = 60.0,
) -> None:
    """Apply a lightweight per-IP sliding-window rate limit."""
    if limit <= 0:
        return
    client_ip = request.client.host if request.client else "unknown"
    key = f"{bucket}:{client_ip}"
    now = time.monotonic()
    cutoff = now - window_seconds
    with _RATE_LIMIT_LOCK:
        stale_keys: list[str] = []
        for existing_key, existing_entries in _RATE_LIMIT_BUCKETS.items():
            while existing_entries and existing_entries[0] <= cutoff:
                existing_entries.popleft()
            if not existing_entries:
                stale_keys.append(existing_key)
        for stale_key in stale_keys:
            del _RATE_LIMIT_BUCKETS[stale_key]
        entries = _RATE_LIMIT_BUCKETS.get(key)
        if entries is not None and len(entries) >= limit:
            raise HTTPException(
                429,
                "Too many requests. Please wait a moment and try again.",
                headers={"Retry-After": str(max(1, int(window_seconds)))},
            )
        if entries is None:
            entries = deque()
            _RATE_LIMIT_BUCKETS[key] = entries
        entries.append(now)


def cookie_secure(request: Request | None = None) -> bool:
    """Default Secure cookies to True unless explicitly disabled or local HTTP."""
    configured = os.environ.get("COOKIE_SECURE")
    if configured is not None and configured.strip() != "":
        return configured.strip() == "1"
    if request is not None:
        scheme = request.url.scheme.lower()
        if scheme == "https":
            return True
        host = (request.url.hostname or "").lower()
        if scheme == "http" and host in {"localhost", "127.0.0.1", "::1", "testserver"}:
            return False
    app_origin = (os.environ.get("APP_ORIGIN") or "").strip()
    if app_origin:
        parsed = urlparse(app_origin)
        if parsed.scheme.lower() == "http" and (parsed.hostname or "").lower() in {
            "localhost",
            "127.0.0.1",
            "::1",
            "testserver",
        }:
            return False
    return True


def verify_origin(request: Request) -> None:
    """Reject cross-origin requests when Origin header is present and untrusted."""
    origin = request.headers.get("origin")
    allowed = getattr(request.app.state, "frontend_origins", ())
    if origin and allowed and origin not in allowed:
        raise HTTPException(403, "Untrusted request origin.")


def verify_csrf_double_submit(
    csrf_header: str | None,
    csrf_cookie: str | None,
    expected_csrf_hash: str | None,
) -> None:
    """Validate double-submit CSRF cookie/header against the stored session hash."""
    if (
        not csrf_header
        or not csrf_cookie
        or not hmac.compare_digest(csrf_header, csrf_cookie)
    ):
        raise HTTPException(403, "CSRF validation failed.")
    if not expected_csrf_hash or not hmac.compare_digest(
        _digest_hex(csrf_header), expected_csrf_hash
    ):
        raise HTTPException(403, "CSRF validation failed.")


PRINTER_SEEDS: tuple[tuple[Any, ...], ...] = ()

router = APIRouter(prefix="/api", tags=["operator"])


def hash_password(password: str) -> str:
    """Create a salted scrypt password hash for a locally provisioned operator."""

    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32
    )
    return (
        "scrypt$16384$8$1$"
        + base64.urlsafe_b64encode(salt).decode()
        + "$"
        + base64.urlsafe_b64encode(derived).decode()
    )


def verify_password(password: str, encoded: str | None) -> bool:
    if not encoded:
        return False
    try:
        algorithm, n, r, p, salt, expected = encoded.split("$", 5)
        if algorithm != "scrypt":
            return False
        actual = hashlib.scrypt(
            password.encode(),
            salt=base64.urlsafe_b64decode(salt.encode()),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=32,
        )
        return hmac.compare_digest(
            actual, base64.urlsafe_b64decode(expected.encode())
        )
    except (ValueError, TypeError):
        return False


def _utc_iso(dt: datetime | None = None) -> str:
    target = datetime.now(UTC) if dt is None else dt.astimezone(UTC)
    return target.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _database_config(request: Request) -> tuple[str, str | None]:
    value = getattr(request.app.state, "database_url", None)
    if not value:
        raise HTTPException(503, "The operator database is not configured.")
    return value, getattr(request.app.state, "auth_token", None)


def _digest_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _json_load(value: Any, default: Any = None) -> Any:
    if value is None:
        return default
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
    return value


def _dict_one(cursor) -> dict[str, Any] | None:
    row = cursor.fetchone()
    if row is None:
        return None
    cols = [col[0] for col in cursor.description]
    return dict(zip(cols, row, strict=True))


def _dicts(cursor) -> list[dict[str, Any]]:
    rows = cursor.fetchall()
    if not rows:
        return []
    cols = [col[0] for col in cursor.description]
    return [dict(zip(cols, row, strict=True)) for row in rows]


def seed_operator_defaults(db) -> None:
    """Seed baseline printers and pickup cubbies idempotently."""

    for printer in PRINTER_SEEDS:
        db.execute(
            """INSERT INTO printers
                   (id, name, model_key, manufacturer, bed_x_mm, bed_y_mm, bed_z_mm)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (id) DO NOTHING""",
            printer,
        )
    for prefix in ("A", "B"):
        for number in range(1, 11):
            db.execute(
                """INSERT INTO cubbies (code, active)
                   VALUES (?, 1)
                   ON CONFLICT (code) DO NOTHING""",
                (f"{prefix}-{number:02d}",),
            )


class ConfirmBedClearRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dispatch_next: bool = True


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    username: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=500)]


class PartOutcomeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    outcome: Literal["success", "bed_adhesion", "filament", "model", "other"]
    cubby_code: str | None = Field(default=None, max_length=20)
    failure_note: str | None = Field(default=None, max_length=1000)
    copy_index: int | None = Field(default=None, ge=0)


class Checklist(BaseModel):
    model_config = ConfigDict(extra="forbid")
    parts_removed: bool
    plate_seated: bool
    door_closed: bool


class CompleteClearanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    checklist: Checklist
    printer_action: Literal["start_next", "hold", "offline"]
    idempotency_key: Annotated[str, StringConstraints(min_length=8, max_length=200)]


class MaintenanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(min_length=1, max_length=1000)
    idempotency_key: Annotated[str, StringConstraints(min_length=8, max_length=200)]


class CancelPrintRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str | None = Field(default=None, max_length=500)


class PrinterConnectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Literal["prusa_link", "prusa_connect", "klipper", "bambu"]
    transport: Literal["direct", "edge_tunnel"] = "direct"
    config: dict[str, Any] = Field(default_factory=dict)
    credentials: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    preserve_credentials: bool = False


class CreatePrinterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = Field(default=None, max_length=64)
    display_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
    ]
    model_key: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
    ] = "custom"
    manufacturer: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
    ]
    build_width_mm: float = Field(default=250.0, gt=0, le=2000)
    build_depth_mm: float = Field(default=220.0, gt=0, le=2000)
    build_height_mm: float = Field(default=270.0, gt=0, le=2000)
    loaded_material: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=50)
    ] | None = None
    loaded_color: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=50)
    ] | None = None
    camera_stream_url: str | None = Field(default=None, max_length=500)
    connection: PrinterConnectionRequest | None = None


class UpdatePrinterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
    ] | None = None
    model_key: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
    ] | None = None
    manufacturer: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
    ] | None = None
    build_width_mm: float | None = Field(default=None, gt=0, le=2000)
    build_depth_mm: float | None = Field(default=None, gt=0, le=2000)
    build_height_mm: float | None = Field(default=None, gt=0, le=2000)
    loaded_material: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=50)
    ] | None = None
    loaded_color: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=50)
    ] | None = None
    camera_stream_url: str | None = Field(default=None, max_length=500)
    connection: PrinterConnectionRequest | None = None


class PrinterCameraRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    camera_stream_url: str | None = Field(default=None, max_length=500)


class BambuCloudLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    email: Annotated[str, StringConstraints(min_length=3, max_length=254)]
    password: str | None = Field(default=None, max_length=500)
    code: str | None = Field(default=None, max_length=32)
    region: Literal["us", "global", "cn"] = "us"
    request_code: bool = False


class BambuCloudDevicesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    access_token: Annotated[str, StringConstraints(min_length=1, max_length=4000)]
    region: Literal["us", "global", "cn"] = "us"


_PRINTER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._+-]{0,63}$")


def _resolve_printer_id(raw_id: str | None, display_name: str) -> str:
    if raw_id is not None and raw_id.strip():
        candidate = raw_id.strip().lower()
    else:
        candidate = re.sub(r"[^a-z0-9]+", "-", display_name.lower()).strip("-")
    if not candidate or not _PRINTER_ID_RE.match(candidate):
        raise HTTPException(
            422,
            "Printer ID must start with a letter or digit and use only a-z, 0-9, ., _, +, or -.",
        )
    return candidate


class EdgeTelemetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: Annotated[str, StringConstraints(min_length=8, max_length=200)]
    state: Literal[
        "offline",
        "available",
        "dispatch_pending",
        "printing",
        "finished_needs_clearing",
        "error",
        "maintenance",
        "held",
    ]
    current_plate_id: UUID | None = None
    telemetry: dict[str, float | int | str | bool | None] = Field(
        default_factory=dict
    )


class CommandAckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["acknowledged", "failed"]


def edge_authorized(
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    expected = os.environ.get("EDGE_RELAY_TOKEN")
    if (
        not expected
        or not authorization
        or not authorization.startswith("Bearer ")
    ):
        raise HTTPException(401, "Edge relay authentication required.")
    if not hmac.compare_digest(authorization[7:], expected):
        raise HTTPException(401, "Invalid edge relay credentials.")


def current_operator(
    request: Request,
    token: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
) -> dict[str, Any]:
    if not token:
        raise HTTPException(401, "Operator sign-in required.")
    db_url, auth_token = _database_config(request)
    now_iso = _utc_iso()
    with open_db(db_url, auth_token=auth_token) as db:
        operator = _dict_one(
            db.execute(
                """SELECT mi.member_id AS id,
                          mi.subject AS username,
                          COALESCE(mi.display_name, mi.verified_email, mi.subject) AS display_name,
                          COALESCE(mi.role, 'operator') AS role,
                          s.csrf_hash,
                          s.expires_at
                   FROM member_sessions s
                   JOIN member_identities mi
                     ON mi.provider = s.provider AND mi.subject = s.subject
                   WHERE s.token_hash = ?
                     AND s.expires_at > ?
                     AND s.organizer = 1
                     AND mi.organizer = 1
                     AND mi.active = 1""",
                (_digest_hex(token), now_iso),
            )
        )
    if not operator:
        raise HTTPException(401, "Operator session expired.")
    return operator


def mutation_operator(
    request: Request,
    operator: Annotated[dict[str, Any], Depends(current_operator)],
    csrf_header: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
    csrf_cookie: Annotated[str | None, Cookie(alias=CSRF_COOKIE)] = None,
) -> dict[str, Any]:
    origin = request.headers.get("origin")
    allowed = getattr(request.app.state, "frontend_origins", ())
    if origin and origin not in allowed:
        raise HTTPException(403, "Untrusted request origin.")
    if (
        not csrf_header
        or not csrf_cookie
        or not hmac.compare_digest(csrf_header, csrf_cookie)
    ):
        raise HTTPException(403, "CSRF validation failed.")
    if not operator.get("csrf_hash") or not hmac.compare_digest(
        _digest_hex(csrf_header), operator["csrf_hash"]
    ):
        raise HTTPException(403, "CSRF validation failed.")
    return operator


@router.post("/auth/operator/login")
def login(
    payload: LoginRequest, request: Request, response: Response
) -> dict[str, Any]:
    verify_origin(request)
    rate_limit = parse_rate_limit("RATE_LIMIT_OPERATOR_LOGIN_PER_MIN", 20)
    check_rate_limit(request, "operator_login", rate_limit)
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        operator = _dict_one(
            db.execute(
                """SELECT member_id AS id,
                          subject AS username,
                          COALESCE(display_name, subject) AS display_name,
                          COALESCE(role, 'operator') AS role,
                          password_hash
                   FROM member_identities
                   WHERE provider = 'hive'
                     AND subject = ?
                     AND organizer = 1
                     AND active = 1""",
                (payload.username,),
            )
        )
        if not operator or not verify_password(
            payload.password, operator["password_hash"]
        ):
            raise HTTPException(401, "Invalid operator credentials.")
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        now = datetime.now(UTC)
        expires = now + timedelta(hours=SESSION_HOURS)
        expires_iso = _utc_iso(expires)
        db.execute(
            """INSERT INTO member_sessions
                   (token_hash, provider, subject, organizer, csrf_hash, expires_at, created_at)
               VALUES (?, 'hive', ?, 1, ?, ?, ?)""",
            (
                _digest_hex(token),
                operator["username"],
                _digest_hex(csrf),
                expires_iso,
                _utc_iso(now),
            ),
        )
    secure = cookie_secure(request)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        secure=secure,
        samesite="lax",
        max_age=SESSION_HOURS * 3600,
        path="/",
    )
    response.set_cookie(
        CSRF_COOKIE,
        csrf,
        httponly=False,
        secure=secure,
        samesite="lax",
        max_age=SESSION_HOURS * 3600,
        path="/",
    )
    return {
        "operator": {
            "id": operator["id"],
            "username": operator["username"],
            "display_name": operator["display_name"],
            "role": operator["role"],
        },
        "expires_at": expires_iso,
    }


@router.get("/auth/session")
def session(
    operator: Annotated[dict[str, Any], Depends(current_operator)],
) -> dict[str, Any]:
    return {
        "operator": {
            "id": operator["id"],
            "username": operator["username"],
            "display_name": operator["display_name"],
            "role": operator["role"],
        },
        "expires_at": operator["expires_at"],
    }


@router.delete("/auth/session", status_code=204)
def logout(
    request: Request,
    response: Response,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
    token: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
) -> None:
    del operator
    if token:
        db_url, auth_token = _database_config(request)
        with open_db(db_url, auth_token=auth_token) as db:
            db.execute(
                "DELETE FROM member_sessions WHERE token_hash = ?",
                (_digest_hex(token),),
            )
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")


def _printer_rows(db, printer_id: str | None = None) -> list[dict[str, Any]]:
    where_sql = "WHERE printers.id = ?" if printer_id is not None else ""
    params: tuple[Any, ...] = (printer_id,) if printer_id is not None else ()
    rows = _dicts(
        db.execute(
            f"""SELECT printers.id,
                      printers.name AS display_name,
                      printers.model_key,
                      printers.manufacturer,
                      printers.bed_x_mm AS build_width_mm,
                      printers.bed_y_mm AS build_depth_mm,
                      printers.bed_z_mm AS build_height_mm,
                      printers.loaded_material,
                      printers.loaded_color,
                      printers.status AS state,
                      printers.held,
                      printers.bed_clear AS bed_cleared,
                      printers.active_batch_id AS current_plate_id,
                      printers.relay_connected,
                      printers.progress_pct,
                      printers.telemetry,
                      printers.last_telemetry_at,
                      printers.camera_stream_url,
                      printers.version,
                      pc.provider AS connection_provider,
                      pc.transport AS connection_transport,
                      pc.config AS connection_config,
                      pc.enabled AS connection_enabled,
                      (SELECT cb.title FROM dispatch_batches cb
                        WHERE cb.id = printers.active_batch_id) AS current_job_title,
                      (SELECT cb.material FROM dispatch_batches cb
                        WHERE cb.id = printers.active_batch_id) AS current_job_material,
                      (SELECT cb.color FROM dispatch_batches cb
                        WHERE cb.id = printers.active_batch_id) AS current_job_color,
                      (SELECT cb.started_at FROM dispatch_batches cb
                        WHERE cb.id = printers.active_batch_id) AS current_job_started_at,
                      (SELECT cb.duration_s FROM dispatch_batches cb
                        WHERE cb.id = printers.active_batch_id) AS current_job_duration_s,
                      (SELECT lb.title FROM dispatch_batches lb
                        WHERE lb.printer_id = printers.id AND lb.state = 'completed'
                        ORDER BY lb.finished_at DESC LIMIT 1) AS last_job_title,
                      (SELECT lb.finished_at FROM dispatch_batches lb
                        WHERE lb.printer_id = printers.id AND lb.state = 'completed'
                        ORDER BY lb.finished_at DESC LIMIT 1) AS last_job_finished_at,
                      CASE
                          WHEN printers.bed_clear = 0
                           AND (
                               (printers.status = 'finished_needs_clearing' AND printers.active_batch_id IS NULL)
                               OR EXISTS (
                                   SELECT 1
                                   FROM dispatch_batches cb
                                   WHERE cb.printer_id = printers.id
                                     AND cb.state = 'canceled'
                                     AND cb.finished_at IS NOT NULL
                                     AND (
                                         printers.bed_cleared_at IS NULL
                                         OR cb.finished_at >= printers.bed_cleared_at
                                     )
                               )
                           )
                          THEN 1
                          ELSE 0
                      END AS needs_bed_clearance
               FROM printers
               LEFT JOIN printer_connections pc ON pc.printer_id = printers.id
               {where_sql}
               ORDER BY printers.name""",
            params,
        )
    )
    from .printers import redact_url_credentials

    for row in rows:
        row["held"] = bool(row["held"])
        row["bed_cleared"] = bool(row["bed_cleared"])
        row["needs_bed_clearance"] = bool(row["needs_bed_clearance"])
        row["relay_connected"] = bool(row["relay_connected"])
        row["telemetry"] = _json_load(row["telemetry"], {})
        row["camera_stream_url"] = redact_url_credentials(row.get("camera_stream_url"))
        row["camera_snapshot_url"] = f"/api/operator/printers/{row['id']}/camera/snapshot"
        provider = row.pop("connection_provider")
        transport = row.pop("connection_transport")
        raw_config = row.pop("connection_config", None)
        enabled = row.pop("connection_enabled")
        config_dict = _json_load(raw_config, {})
        if isinstance(config_dict, dict) and isinstance(config_dict.get("camera_url"), str):
            config_dict = dict(config_dict)
            config_dict["camera_url"] = redact_url_credentials(config_dict["camera_url"])
        row["connection"] = (
            {
                "provider": provider,
                "transport": transport,
                "config": config_dict if isinstance(config_dict, dict) else {},
                "enabled": bool(enabled),
            }
            if provider
            else None
        )
    return rows


@router.get("/operator/dashboard")
def dashboard(
    request: Request,
    operator: Annotated[dict[str, Any], Depends(current_operator)],
) -> dict[str, Any]:
    db_url, auth_token = _database_config(request)
    now_iso = _utc_iso()
    with open_db(db_url, auth_token=auth_token) as db:
        shift = _dict_one(
            db.execute(
                """SELECT id, starts_at, ends_at
                   FROM staff_shifts
                   WHERE starts_at <= ? AND ends_at > ?
                   ORDER BY ends_at
                   LIMIT 1""",
                (now_iso, now_iso),
            )
        )
        tasks = _dicts(
            db.execute(
                """SELECT b.id,
                          b.title,
                          b.printer_id,
                          pr.name AS printer_name,
                          b.finished_at,
                          b.version,
                          count(bi.part_id) AS part_count
                   FROM dispatch_batches b
                   JOIN printers pr ON pr.id = b.printer_id
                   LEFT JOIN dispatch_batch_items bi ON bi.batch_id = b.id
                   WHERE b.state = 'awaiting_clearance'
                   GROUP BY b.id, b.title, b.printer_id, pr.name, b.finished_at, b.version
                   ORDER BY (b.finished_at IS NULL), b.finished_at"""
            )
        )
        upcoming = _dicts(
            db.execute(
                """SELECT b.id, b.title, b.printer_id, pr.name AS printer_name, b.state AS status,
                          b.duration_s, b.started_at, b.material, b.color
                   FROM dispatch_batches b
                   LEFT JOIN printers pr ON pr.id = b.printer_id
                   WHERE b.state IN ('printing', 'dispatch_pending', 'ready')
                   ORDER BY b.created_at
                   LIMIT 6"""
            )
        )
        printers = _printer_rows(db)
        task_parts: dict[str, list[dict[str, Any]]] = {}
        task_ids = [str(t["id"]) for t in tasks]
        if task_ids:
            placeholders = ",".join("?" for _ in task_ids)
            for row in _dicts(
                db.execute(
                    f"""SELECT bi.batch_id, bi.part_id, bi.copy_index, sp.filename, s.title, s.email,
                               sp.material, sp.color
                        FROM dispatch_batch_items bi
                        JOIN print_submission_parts sp ON sp.id = bi.part_id
                        JOIN print_submissions s ON s.id = sp.submission_id
                        WHERE bi.batch_id IN ({placeholders})""",
                    tuple(task_ids),
                )
            ):
                task_parts.setdefault(str(row["batch_id"]), []).append(row)
        for task in tasks:
            task["parts"] = task_parts.get(str(task["id"]), [])
        pending_approvals = _dicts(
            db.execute(
                """SELECT s.id,
                          s.title,
                          s.email,
                          s.created_at,
                          count(p.id) AS part_count,
                          coalesce(sum(p.copies), 0) AS total_copies
                   FROM print_submissions s
                   LEFT JOIN print_submission_parts p ON p.submission_id = s.id
                   WHERE s.approval_status = 'pending'
                   GROUP BY s.id, s.title, s.email, s.created_at
                   ORDER BY s.created_at ASC
                   LIMIT 20"""
            )
        )
        pending_count_row = _dict_one(
            db.execute(
                "SELECT count(*) AS total FROM print_submissions WHERE approval_status = 'pending'"
            )
        )
        queue_count_row = _dict_one(
            db.execute(
                """SELECT count(*) AS total
                   FROM print_submissions s
                   WHERE COALESCE(s.approval_status, 'pending') != 'rejected'
                     AND (
                         s.status IN ('submitted', 'slicing', 'queued', 'printing')
                         OR EXISTS (
                             SELECT 1 FROM print_submission_parts sp
                             WHERE sp.submission_id = s.id
                               AND sp.lifecycle_status IN (
                                   'submitted', 'slicing', 'queued', 'printing',
                                   'awaiting_clearance', 'requeued'
                               )
                         )
                     )"""
            )
        )
    return {
        "operator": {
            "id": operator["id"],
            "display_name": operator["display_name"],
            "role": operator["role"],
        },
        "shift": shift,
        "tasks": tasks,
        "upcoming": upcoming,
        "printers": printers,
        "pending_approvals": pending_approvals,
        "pending_approval_count": int(pending_count_row["total"]) if pending_count_row else 0,
        "queue_count": int(queue_count_row["total"]) if queue_count_row else 0,
        "server_time": now_iso,
    }


@router.get("/operator/printers")
def printers(
    request: Request,
    _: Annotated[dict[str, Any], Depends(current_operator)],
) -> dict[str, Any]:
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        return {"printers": _printer_rows(db), "server_time": _utc_iso()}


@router.post("/operator/printers", status_code=201)
def create_printer(
    payload: CreatePrinterRequest,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    from .printer_gateway import refresh_printer, upsert_connection_spec
    from .printers import (
        PrinterConfigError,
        PrinterConnectionSpec,
        validate_camera_url,
        validate_connection_spec,
    )

    printer_id = _resolve_printer_id(payload.id, payload.display_name)
    camera_url: str | None = None
    if isinstance(payload.camera_stream_url, str) and payload.camera_stream_url.strip():
        try:
            camera_url = validate_camera_url(payload.camera_stream_url)
        except PrinterConfigError as error:
            raise HTTPException(422, str(error)) from error
    spec: PrinterConnectionSpec | None = None
    if payload.connection is not None:
        spec = PrinterConnectionSpec(
            printer_id=printer_id,
            provider=payload.connection.provider,
            transport=payload.connection.transport,
            config=payload.connection.config,
            credentials=payload.connection.credentials,
            enabled=payload.connection.enabled,
        )
        try:
            validate_connection_spec(spec)
        except PrinterConfigError as error:
            raise HTTPException(422, str(error)) from error

    db_url, auth_token = _database_config(request)
    now_iso = _utc_iso()
    with open_db(db_url, auth_token=auth_token) as db:
        existing = db.execute(
            "SELECT 1 FROM printers WHERE id = ?", (printer_id,)
        ).fetchone()
        if existing is not None:
            raise HTTPException(409, "A printer with this ID already exists.")
        db.execute(
            """INSERT INTO printers
                   (id, name, model_key, manufacturer, bed_x_mm, bed_y_mm, bed_z_mm,
                    loaded_material, loaded_color, camera_stream_url, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                printer_id,
                payload.display_name,
                payload.model_key,
                payload.manufacturer,
                payload.build_width_mm,
                payload.build_depth_mm,
                payload.build_height_mm,
                (payload.loaded_material or "").strip() or None,
                (payload.loaded_color or "").strip() or None,
                camera_url,
                now_iso,
            ),
        )
        db.execute(
            """INSERT INTO audit_events
                   (member_id, event_type, entity_type, entity_id, details, created_at)
               VALUES (?, 'printer_created', 'printer', ?, ?, ?)""",
            (
                operator["id"],
                printer_id,
                json.dumps(
                    {
                        "display_name": payload.display_name,
                        "provider": spec.provider if spec else None,
                    }
                ),
                now_iso,
            ),
        )

    if spec is not None:
        upsert_connection_spec(spec, db_url, auth_token=auth_token)
        try:
            refresh_printer(printer_id, db_url, auth_token=auth_token)
        except Exception:
            LOG.debug("initial refresh failed for %s", printer_id, exc_info=True)

    with open_db(db_url, auth_token=auth_token) as db:
        rows = _printer_rows(db, printer_id)
        printer = rows[0] if rows else None
    return {"printer": printer}


@router.patch("/operator/printers/{printer_id}")
def update_printer(
    printer_id: str,
    payload: UpdatePrinterRequest,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    from .printer_gateway import refresh_printer, upsert_connection_spec
    from .printers import (
        PrinterConfigError,
        PrinterConnectionSpec,
        redact_url_credentials,
        validate_camera_url,
    )

    db_url, auth_token = _database_config(request)
    now_iso = _utc_iso()
    fields_set = payload.model_fields_set

    camera_url: str | None = None
    update_camera = "camera_stream_url" in fields_set
    if update_camera and isinstance(payload.camera_stream_url, str) and payload.camera_stream_url.strip():
        try:
            camera_url = validate_camera_url(payload.camera_stream_url)
        except PrinterConfigError as error:
            raise HTTPException(422, str(error)) from error

    if payload.connection is not None:
        with open_db(db_url, auth_token=auth_token) as db:
            if db.execute("SELECT 1 FROM printers WHERE id = ?", (printer_id,)).fetchone() is None:
                raise HTTPException(404, "Printer not found.")
        spec = PrinterConnectionSpec(
            printer_id=printer_id,
            provider=payload.connection.provider,
            transport=payload.connection.transport,
            config=payload.connection.config,
            credentials=payload.connection.credentials,
            enabled=payload.connection.enabled,
        )
        try:
            upsert_connection_spec(
                spec,
                db_url,
                auth_token=auth_token,
                preserve_credentials=payload.connection.preserve_credentials,
            )
        except PrinterConfigError as error:
            raise HTTPException(422, str(error)) from error

    with open_db(db_url, auth_token=auth_token) as db:
        existing = _dict_one(
            db.execute(
                """SELECT id, name, model_key, manufacturer,
                          bed_x_mm, bed_y_mm, bed_z_mm,
                          loaded_material, loaded_color, camera_stream_url
                   FROM printers WHERE id = ?""",
                (printer_id,),
            )
        )
        if existing is None:
            raise HTTPException(404, "Printer not found.")

        next_name = payload.display_name if payload.display_name is not None else existing["name"]
        next_model_key = payload.model_key if payload.model_key is not None else existing["model_key"]
        next_manufacturer = payload.manufacturer if payload.manufacturer is not None else existing["manufacturer"]
        next_w = payload.build_width_mm if payload.build_width_mm is not None else existing["bed_x_mm"]
        next_d = payload.build_depth_mm if payload.build_depth_mm is not None else existing["bed_y_mm"]
        next_h = payload.build_height_mm if payload.build_height_mm is not None else existing["bed_z_mm"]
        next_loaded_material = (
            ((payload.loaded_material or "").strip() or None)
            if "loaded_material" in fields_set
            else existing["loaded_material"]
        )
        next_loaded_color = (
            ((payload.loaded_color or "").strip() or None)
            if "loaded_color" in fields_set
            else existing["loaded_color"]
        )
        next_camera = camera_url if update_camera else existing["camera_stream_url"]
        if (
            update_camera
            and existing["camera_stream_url"]
            and next_camera is not None
            and next_camera == redact_url_credentials(existing["camera_stream_url"])
        ):
            next_camera = existing["camera_stream_url"]

        db.execute(
            """UPDATE printers
               SET name = ?,
                   model_key = ?,
                   manufacturer = ?,
                   bed_x_mm = ?,
                   bed_y_mm = ?,
                   bed_z_mm = ?,
                   loaded_material = ?,
                   loaded_color = ?,
                   camera_stream_url = ?,
                   version = version + 1,
                   updated_at = ?
               WHERE id = ?""",
            (
                next_name,
                next_model_key,
                next_manufacturer,
                next_w,
                next_d,
                next_h,
                next_loaded_material,
                next_loaded_color,
                next_camera,
                now_iso,
                printer_id,
            ),
        )
        db.execute(
            """INSERT INTO audit_events
                   (member_id, event_type, entity_type, entity_id, details, created_at)
               VALUES (?, 'printer_updated', 'printer', ?, ?, ?)""",
            (
                operator["id"],
                printer_id,
                json.dumps(
                    {
                        "display_name": next_name,
                        "provider": payload.connection.provider if payload.connection else None,
                    }
                ),
                now_iso,
            ),
        )

    if payload.connection is not None and payload.connection.enabled:
        try:
            refresh_printer(printer_id, db_url, auth_token=auth_token)
        except Exception:
            LOG.debug("post-edit refresh failed for %s", printer_id, exc_info=True)

    with open_db(db_url, auth_token=auth_token) as db:
        rows = _printer_rows(db, printer_id)
        updated = rows[0] if rows else None
    return {"printer": updated}


@router.delete("/operator/printers/{printer_id}")
def delete_printer(
    printer_id: str,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    db_url, auth_token = _database_config(request)
    now_iso = _utc_iso()
    with open_db(db_url, auth_token=auth_token) as db:
        printer = _dict_one(
            db.execute(
                """DELETE FROM printers
                   WHERE id = ?
                     AND status NOT IN ('printing', 'dispatch_pending', 'finished_needs_clearing')
                     AND active_batch_id IS NULL
                   RETURNING name""",
                (printer_id,),
            )
        )
        if printer is None:
            if db.execute("SELECT 1 FROM printers WHERE id = ?", (printer_id,)).fetchone() is None:
                raise HTTPException(404, "Printer not found.")
            raise HTTPException(409, "Cannot delete a printer with an active print or pending clearance.")
        db.execute(
            """INSERT INTO audit_events
                   (member_id, event_type, entity_type, entity_id, details, created_at)
               VALUES (?, 'printer_deleted', 'printer', ?, ?, ?)""",
            (
                operator["id"],
                printer_id,
                json.dumps({"display_name": printer["name"]}),
                now_iso,
            ),
        )
    return {"ok": True, "deleted": printer_id}


@router.get("/operator/clearance-tasks/{plate_id}")
def clearance_task(
    plate_id: UUID,
    request: Request,
    _: Annotated[dict[str, Any], Depends(current_operator)],
) -> dict[str, Any]:
    batch_id = str(plate_id)
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        plate = _dict_one(
            db.execute(
                """SELECT b.id,
                          b.printer_id,
                          b.printer_model_key,
                          b.title,
                          b.material,
                          b.color,
                          b.profile,
                          b.state AS status,
                          b.duration_s,
                          b.started_at,
                          b.finished_at,
                          b.cleared_at,
                          b.cleared_by,
                          b.version,
                          b.created_at,
                          pr.name AS printer_name,
                          pr.status AS printer_state,
                          pr.bed_x_mm AS plate_width_mm,
                          pr.bed_y_mm AS plate_depth_mm,
                          pr.telemetry,
                          pr.relay_connected
                   FROM dispatch_batches b
                   JOIN printers pr ON pr.id = b.printer_id
                   WHERE b.id = ?""",
                (batch_id,),
            )
        )
        if not plate:
            raise HTTPException(404, "Clearance task not found.")
        plate["telemetry"] = _json_load(plate["telemetry"], {})
        plate["relay_connected"] = bool(plate["relay_connected"])
        parts = _dicts(
            db.execute(
                """SELECT bi.part_id,
                          bi.copy_index,
                          COALESCE(bi.placement_x_mm, 0) AS x_mm,
                          COALESCE(bi.placement_y_mm, 0) AS y_mm,
                          bi.width_mm,
                          bi.height_mm,
                          bi.rotated_90 AS rotated,
                          bi.outcome,
                          bi.failure_note,
                          bi.cubby_code,
                          sp.filename,
                          sp.profile,
                          sp.material,
                          sp.color,
                          sp.supports,
                          sp.support_angle,
                          sp.infill_percent,
                          sp.units,
                          sp.scale_percent,
                          sp.copies,
                          sp.mirror,
                          sp.rotation,
                          sp.lifecycle_status,
                          s.title,
                          s.email,
                          s.id AS submission_id
                   FROM dispatch_batch_items bi
                   JOIN print_submission_parts sp ON sp.id = bi.part_id
                   JOIN print_submissions s ON s.id = sp.submission_id
                   WHERE bi.batch_id = ?
                   ORDER BY sp.position, bi.copy_index""",
                (batch_id,),
            )
        )
        for part in parts:
            part["rotated"] = bool(part["rotated"])
            part["settings"] = {
                "profile": part.pop("profile"),
                "material": part.pop("material"),
                "color": part.pop("color"),
                "supports": part.pop("supports"),
                "supportAngle": part.pop("support_angle"),
                "infillPercent": part.pop("infill_percent"),
                "units": part.pop("units"),
                "scalePercent": part.pop("scale_percent"),
                "copies": part.pop("copies"),
                "mirror": bool(part.pop("mirror")),
                "rotation": _json_load(part.pop("rotation"), []),
            }
        next_plate = _dict_one(
            db.execute(
                APPROVED_BATCHES_CTE + """SELECT id, title, duration_s, material, color
                   FROM dispatch_batches
                   WHERE (printer_id = ? OR (printer_id IS NULL AND printer_model_key = ?))
                     AND state = 'ready'
                     AND id IN (SELECT batch_id FROM approved_batch_items)
                   ORDER BY created_at, id
                   LIMIT 1""",
                (plate["printer_id"], plate["printer_model_key"]),
            )
        )
        cubbies = [
            row[0]
            for row in db.execute(
                "SELECT code FROM cubbies WHERE active = 1 ORDER BY code"
            ).fetchall()
        ]
        shift = _dict_one(
            db.execute(
                """SELECT id, starts_at, ends_at
                   FROM staff_shifts
                   WHERE starts_at <= ? AND ends_at > ?
                   ORDER BY ends_at
                   LIMIT 1""",
                (_utc_iso(), _utc_iso()),
            )
        )
    return {
        "plate": plate,
        "parts": parts,
        "next_plate": next_plate,
        "available_cubbies": cubbies,
        "shift": shift,
    }


@router.patch("/operator/clearance-tasks/{plate_id}/parts/{part_id}")
def set_part_outcome(
    plate_id: UUID,
    part_id: UUID,
    payload: PartOutcomeRequest,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    batch_id = str(plate_id)
    part_id_str = str(part_id)
    now_iso = _utc_iso()
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        plate = _dict_one(
            db.execute(
                "SELECT id, state, version FROM dispatch_batches WHERE id = ?",
                (batch_id,),
            )
        )
        if not plate:
            raise HTTPException(404, "Clearance task not found.")
        if plate["state"] != "awaiting_clearance":
            raise HTTPException(409, "This plate is no longer awaiting clearance.")
        if plate["version"] != payload.expected_version:
            raise HTTPException(409, "This task changed. Refresh before continuing.")
        cubby = payload.cubby_code.strip().upper() if payload.cubby_code else None
        if payload.outcome == "success" and not cubby:
            raise HTTPException(422, "Choose a pickup cubby for a successful part.")
        if (
            cubby
            and not db.execute(
                "SELECT 1 FROM cubbies WHERE code = ? AND active = 1", (cubby,)
            ).fetchone()
        ):
            raise HTTPException(422, "Choose an active pickup cubby.")
        if payload.copy_index is not None:
            updated = db.execute(
                """UPDATE dispatch_batch_items
                   SET outcome = ?, cubby_code = ?, failure_note = ?, removed_at = ?
                   WHERE batch_id = ? AND part_id = ? AND copy_index = ?
                   RETURNING part_id""",
                (
                    payload.outcome,
                    cubby,
                    payload.failure_note,
                    now_iso,
                    batch_id,
                    part_id_str,
                    payload.copy_index,
                ),
            ).fetchone()
        else:
            updated = db.execute(
                """UPDATE dispatch_batch_items
                   SET outcome = ?, cubby_code = ?, failure_note = ?, removed_at = ?
                   WHERE batch_id = ? AND part_id = ?
                   RETURNING part_id""",
                (
                    payload.outcome,
                    cubby,
                    payload.failure_note,
                    now_iso,
                    batch_id,
                    part_id_str,
                ),
            ).fetchone()
        if updated is None:
            raise HTTPException(404, "Part is not on this plate.")
        bumped = db.execute(
            """UPDATE dispatch_batches
               SET version = version + 1, updated_at = ?
               WHERE id = ? AND state = 'awaiting_clearance' AND version = ?
               RETURNING version""",
            (now_iso, batch_id, payload.expected_version),
        ).fetchone()
        if bumped is None:
            raise HTTPException(409, "This task changed. Refresh before continuing.")
        version = bumped[0]
        db.execute(
            """INSERT INTO audit_events
                   (member_id, event_type, entity_type, entity_id, details, created_at)
               VALUES (?, 'part_outcome', 'part', ?, ?, ?)""",
            (
                operator["id"],
                part_id_str,
                json.dumps({"outcome": payload.outcome, "cubby": cubby}),
                now_iso,
            ),
        )
    return {
        "part_id": part_id_str,
        "outcome": payload.outcome,
        "cubby_code": cubby,
        "version": version,
    }


def _sync_submission_status(db, submission_id: str, now_iso: str) -> None:
    sub = _dict_one(
        db.execute(
            "SELECT approval_status FROM print_submissions WHERE id = ?",
            (submission_id,),
        )
    )
    if sub is None:
        return
    part_rows = _dicts(
        db.execute(
            """SELECT lifecycle_status, current_cubby_code
               FROM print_submission_parts
               WHERE submission_id = ?""",
            (submission_id,),
        )
    )
    if sub["approval_status"] == "rejected":
        next_status = "canceled"
    elif not part_rows:
        return
    else:
        statuses = {str(r["lifecycle_status"]) for r in part_rows}
        if "printing" in statuses or "awaiting_clearance" in statuses:
            next_status = "printing"
        elif statuses == {"canceled"}:
            next_status = "canceled"
        elif statuses <= {"picked_up", "canceled"} and "picked_up" in statuses:
            next_status = "picked_up"
        elif statuses <= {"ready_for_pickup", "picked_up", "canceled"} and "ready_for_pickup" in statuses:
            next_status = "ready"
        elif "needs_student_action" in statuses and not (
            statuses & {"submitted", "slicing", "queued", "requeued"}
        ):
            next_status = "failed"
        elif statuses & {"queued", "requeued"}:
            next_status = "queued"
        else:
            next_status = "submitted"

    cubby = next(
        (
            str(r["current_cubby_code"])
            for r in part_rows
            if r.get("current_cubby_code")
        ),
        None,
    )
    db.execute(
        """UPDATE print_submissions
           SET status = ?,
               cubby = COALESCE(?, cubby),
               updated_at = ?
           WHERE id = ?""",
        (next_status, cubby, now_iso, submission_id),
    )


@router.post("/operator/clearance-tasks/{plate_id}/complete")
def complete_clearance(
    plate_id: UUID,
    payload: CompleteClearanceRequest,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
    background_tasks: BackgroundTasks,
) -> dict[str, Any]:
    if not all(payload.checklist.model_dump().values()):
        raise HTTPException(
            422, "Complete every safety check before clearing the bed."
        )
    batch_id = str(plate_id)
    now_dt = datetime.now(UTC)
    now_iso = _utc_iso(now_dt)
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        duplicate = _dict_one(
            db.execute(
                """SELECT action_type, entity_id, response
                   FROM operator_actions
                   WHERE idempotency_key = ?""",
                (payload.idempotency_key,),
            )
        )
        if duplicate:
            if (
                duplicate["action_type"] != "complete_clearance"
                or duplicate["entity_id"] != batch_id
            ):
                raise HTTPException(
                    409,
                    "This idempotency key was already used for a different action.",
                )
            return {
                **_json_load(duplicate["response"], {}),
                "idempotent_replay": True,
            }
        plate = _dict_one(
            db.execute("SELECT * FROM dispatch_batches WHERE id = ?", (batch_id,))
        )
        if not plate:
            raise HTTPException(404, "Clearance task not found.")
        if (
            plate["state"] != "awaiting_clearance"
            or plate["version"] != payload.expected_version
        ):
            raise HTTPException(
                409, "This clearance task changed. Refresh before continuing."
            )
        missing = db.execute(
            "SELECT count(*) FROM dispatch_batch_items WHERE batch_id = ? AND outcome IS NULL",
            (batch_id,),
        ).fetchone()[0]
        if missing:
            raise HTTPException(
                422, "Record an outcome for every part before clearing the bed."
            )

        parts = _dicts(
            db.execute(
                """SELECT bi.part_id, bi.copy_index, bi.outcome, bi.cubby_code, bi.failure_note,
                          sp.submission_id, sp.copies
                   FROM dispatch_batch_items bi
                   JOIN print_submission_parts sp ON sp.id = bi.part_id
                   WHERE bi.batch_id = ?
                   ORDER BY sp.position, bi.copy_index""",
                (batch_id,),
            )
        )
        items_by_part: dict[str, list[dict[str, Any]]] = {}
        for item in parts:
            items_by_part.setdefault(str(item["part_id"]), []).append(item)

        notifications_queued = 0
        for part_id_str, part_items in items_by_part.items():
            total_copies = max(1, int(part_items[0].get("copies") or 1))
            all_item_rows = db.execute(
                """SELECT dbi.batch_id, dbi.copy_index, b.state, dbi.outcome
                   FROM dispatch_batch_items dbi
                   JOIN dispatch_batches b ON b.id = dbi.batch_id
                   WHERE dbi.part_id = ?""",
                (part_id_str,),
            ).fetchall()
            succeeded_copies: set[int] = set()
            active_states: set[str] = set()
            for r_batch_id, r_copy_idx, r_state, r_outcome in all_item_rows:
                c_idx = int(r_copy_idx or 0)
                eff_state = "completed" if str(r_batch_id) == batch_id else str(r_state or "")
                eff_out = None if r_outcome is None else str(r_outcome)
                if eff_state == "completed" and eff_out == "success":
                    succeeded_copies.add(c_idx)
                elif eff_state in ("ready", "dispatch_pending", "printing", "awaiting_clearance"):
                    active_states.add(eff_state)

            has_model_fail = any(p["outcome"] == "model" for p in part_items)
            requeue_failures = sum(
                1 for p in part_items if p["outcome"] not in ("success", "model")
            )
            new_cubby = next(
                (p["cubby_code"] for p in part_items if p["outcome"] == "success" and p["cubby_code"]),
                None,
            )
            failure_note = next(
                (p["failure_note"] for p in part_items if p["failure_note"]),
                None,
            )

            if has_model_fail:
                state = "needs_student_action"
            elif len(succeeded_copies) >= total_copies:
                state = "ready_for_pickup"
            elif "awaiting_clearance" in active_states:
                state = "awaiting_clearance"
            elif "printing" in active_states:
                state = "printing"
            elif active_states:
                state = "queued"
            elif requeue_failures > 0:
                state = "requeued"
            else:
                state = "submitted"

            if len(succeeded_copies) == 0 and not has_model_fail and requeue_failures > 0:
                db.execute(
                    """UPDATE print_submission_parts
                       SET lifecycle_status = ?,
                           current_cubby_code = NULL,
                           retry_count = retry_count + ?,
                           updated_at = ?,
                           version = version + 1
                       WHERE id = ?""",
                    (state, requeue_failures, now_iso, part_id_str),
                )
            else:
                db.execute(
                    """UPDATE print_submission_parts
                       SET lifecycle_status = ?,
                           current_cubby_code = COALESCE(?, current_cubby_code),
                           retry_count = retry_count + ?,
                           updated_at = ?,
                           version = version + 1
                       WHERE id = ?""",
                    (state, new_cubby, requeue_failures, now_iso, part_id_str),
                )
            if state in ("ready_for_pickup", "needs_student_action", "requeued"):
                db.execute(
                    """INSERT INTO notification_outbox
                           (id, part_id, event_type, payload, created_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (
                        str(uuid4()),
                        part_id_str,
                        state,
                        json.dumps({"cubby": new_cubby, "reason": failure_note}),
                        now_iso,
                    ),
                )
                notifications_queued += 1
        for sub_id in sorted({str(part["submission_id"]) for part in parts}):
            _sync_submission_status(db, sub_id, now_iso)

        cleared = db.execute(
            """UPDATE dispatch_batches
               SET state = 'completed',
                   cleared_at = ?,
                   cleared_by = ?,
                   version = version + 1,
                   updated_at = ?
               WHERE id = ? AND state = 'awaiting_clearance' AND version = ?
               RETURNING id""",
            (
                now_iso,
                operator["id"],
                now_iso,
                batch_id,
                payload.expected_version,
            ),
        ).fetchone()
        if cleared is None:
            raise HTTPException(
                409, "This clearance task changed. Refresh before continuing."
            )

        command = None
        next_plate = None
        has_staff_shifts = False
        remaining = 0.0
        if payload.printer_action == "start_next":
            from .priority_scheduling import StaffShift, remaining_staffed_seconds

            shift_rows = _dicts(
                db.execute("SELECT starts_at, ends_at FROM staff_shifts")
            )
            has_staff_shifts = bool(shift_rows)
            shifts: list[StaffShift] = []
            for row in shift_rows:
                try:
                    raw_start = datetime.fromisoformat(str(row["starts_at"]))
                    raw_end = datetime.fromisoformat(str(row["ends_at"]))
                    if raw_start.tzinfo is None or raw_start.utcoffset() is None:
                        raw_start = raw_start.replace(tzinfo=UTC)
                    if raw_end.tzinfo is None or raw_end.utcoffset() is None:
                        raw_end = raw_end.replace(tzinfo=UTC)
                    start_dt = raw_start.astimezone(UTC)
                    end_dt = raw_end.astimezone(UTC)
                    if end_dt > start_dt:
                        shifts.append(StaffShift(start=start_dt, end=end_dt))
                except (ValueError, TypeError):
                    continue
            remaining = remaining_staffed_seconds(shifts, now_dt)
            if remaining > 0:
                next_plate = _dict_one(
                    db.execute(
                        APPROVED_BATCHES_CTE + """SELECT id, title, duration_s, material, color
                           FROM dispatch_batches
                           WHERE (printer_id = ? OR (printer_id IS NULL AND printer_model_key = ?))
                             AND state = 'ready'
                             AND id IN (SELECT batch_id FROM approved_batch_items)
                             AND duration_s IS NOT NULL
                             AND duration_s < ?
                           ORDER BY initial_priority DESC, submitted_at, id
                           LIMIT 1""",
                        (plate["printer_id"], plate["printer_model_key"], remaining),
                    )
                )
            if next_plate:
                db.execute(
                    """UPDATE dispatch_batches
                       SET state = 'dispatch_pending',
                           printer_id = ?,
                           version = version + 1,
                           updated_at = ?
                       WHERE id = ?""",
                    (plate["printer_id"], now_iso, next_plate["id"]),
                )
                db.execute(
                    """UPDATE printers
                       SET status = 'dispatch_pending',
                           bed_clear = 0,
                           bed_cleared_by = ?,
                           bed_cleared_at = ?,
                           held = 0,
                           active_batch_id = ?,
                           version = version + 1,
                           updated_at = ?
                       WHERE id = ?""",
                    (
                        operator["id"],
                        now_iso,
                        next_plate["id"],
                        now_iso,
                        plate["printer_id"],
                    ),
                )
                command_id = str(uuid4())
                command = _dict_one(
                    db.execute(
                        """INSERT INTO printer_commands
                               (id, printer_id, batch_id, command_type, status,
                                idempotency_key, payload, created_at)
                           VALUES (?, ?, ?, 'dispatch', 'pending', ?, ?, ?)
                           RETURNING id, printer_id, batch_id AS plate_id, status""",
                        (
                            command_id,
                            plate["printer_id"],
                            next_plate["id"],
                            payload.idempotency_key,
                            json.dumps({"plate_id": next_plate["id"]}),
                            now_iso,
                        ),
                    )
                )
            else:
                db.execute(
                    """UPDATE printers
                       SET status = 'available',
                           bed_clear = 1,
                           bed_cleared_by = ?,
                           bed_cleared_at = ?,
                           held = 0,
                           active_batch_id = NULL,
                           version = version + 1,
                           updated_at = ?
                       WHERE id = ?""",
                    (operator["id"], now_iso, now_iso, plate["printer_id"]),
                )
        else:
            state = "held" if payload.printer_action == "hold" else "maintenance"
            command_id = str(uuid4())
            command = _dict_one(
                db.execute(
                    """INSERT INTO printer_commands
                           (id, printer_id, command_type, status, idempotency_key, payload, created_at)
                       VALUES (?, ?, ?, 'pending', ?, ?, ?)
                       RETURNING id, printer_id, batch_id AS plate_id, status""",
                    (
                        command_id,
                        plate["printer_id"],
                        "hold" if state == "held" else "offline",
                        payload.idempotency_key,
                        json.dumps({"reason": "operator_clearance"}),
                        now_iso,
                    ),
                )
            )
            db.execute(
                """UPDATE printers
                   SET status = ?,
                       bed_clear = 1,
                       bed_cleared_by = ?,
                       bed_cleared_at = ?,
                       held = ?,
                       active_batch_id = NULL,
                       version = version + 1,
                       updated_at = ?
                   WHERE id = ?""",
                (
                    state,
                    operator["id"],
                    now_iso,
                    int(state == "held"),
                    now_iso,
                    plate["printer_id"],
                ),
            )
        db.execute(
            """INSERT INTO audit_events
                   (member_id, event_type, entity_type, entity_id, details, created_at)
               VALUES (?, 'bed_cleared', 'plate', ?, ?, ?)""",
            (
                operator["id"],
                batch_id,
                json.dumps(
                    {
                        "printer_action": payload.printer_action,
                        "checklist": payload.checklist.model_dump(),
                    }
                ),
                now_iso,
            ),
        )
        result = {
            "task_status": "completed",
            "printer_status": (
                "dispatch_pending"
                if next_plate
                else (
                    "available"
                    if payload.printer_action == "start_next"
                    else payload.printer_action
                )
            ),
            "next_plate": next_plate,
            "command": command,
            "notifications_queued": notifications_queued,
        }
        db.execute(
            """INSERT INTO operator_actions
                   (idempotency_key, member_id, action_type, entity_id, response, created_at)
               VALUES (?, ?, 'complete_clearance', ?, ?, ?)""",
            (
                payload.idempotency_key,
                operator["id"],
                batch_id,
                json.dumps(result),
                now_iso,
            ),
        )
    from . import dispatch_worker
    from .email_service import flush_notification_outbox

    background_tasks.add_task(flush_notification_outbox, db_url, auth_token)
    if (
        payload.printer_action == "start_next"
        and next_plate is None
        and (not has_staff_shifts or remaining > 0)
    ):
        background_tasks.add_task(
            dispatch_worker.schedule_and_dispatch_printers,
            db_url,
            auth_token=auth_token,
        )
    return result


@router.get("/operator/completed-prints")
def completed_prints(
    request: Request,
    _: Annotated[dict[str, Any], Depends(current_operator)],
    range: Literal["today", "week"] = "today",
) -> dict[str, Any]:
    days = 1 if range == "today" else 7
    cutoff = _utc_iso(datetime.now(UTC) - timedelta(days=days))
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        rows = _dicts(
            db.execute(
                """WITH ranked AS (
                       SELECT sp.id AS part_id,
                              s.title,
                              s.email,
                              p.name AS printer_name,
                              pl.finished_at,
                              pl.cleared_at,
                              s.created_at AS submitted_at,
                              (
                                  SELECT COALESCE(mi.display_name, mi.subject)
                                  FROM member_identities mi
                                  WHERE mi.member_id = pl.cleared_by
                                  ORDER BY mi.provider
                                  LIMIT 1
                              ) AS cleared_by,
                              COALESCE(dbi.cubby_code, sp.current_cubby_code) AS cubby_code,
                              sp.lifecycle_status,
                              dbi.outcome,
                              dbi.failure_note,
                              ROW_NUMBER() OVER (
                                  PARTITION BY sp.id, dbi.copy_index
                                  ORDER BY pl.finished_at DESC, pl.updated_at DESC
                              ) AS rn
                       FROM dispatch_batch_items dbi
                       JOIN dispatch_batches pl ON pl.id = dbi.batch_id
                       JOIN print_submission_parts sp ON sp.id = dbi.part_id
                       JOIN print_submissions s ON s.id = sp.submission_id
                       LEFT JOIN printers p ON p.id = pl.printer_id
                       WHERE pl.finished_at >= ?
                   )
                   SELECT part_id, title, email, printer_name, finished_at, cleared_at,
                          cleared_by, cubby_code, lifecycle_status, outcome, failure_note
                   FROM ranked
                   WHERE rn = 1
                   ORDER BY finished_at DESC, submitted_at DESC""",
                (cutoff,),
            )
        )
    return {"prints": rows}


@router.post("/operator/parts/{part_id}/picked-up")
def mark_picked_up(
    part_id: UUID,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    part_id_str = str(part_id)
    now_iso = _utc_iso()
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        row = _dict_one(
            db.execute(
                """UPDATE print_submission_parts
                   SET lifecycle_status = 'picked_up',
                       updated_at = ?,
                       version = version + 1
                   WHERE id = ? AND lifecycle_status = 'ready_for_pickup'
                   RETURNING id, submission_id, lifecycle_status, current_cubby_code""",
                (now_iso, part_id_str),
            )
        )
        if not row:
            raise HTTPException(409, "This part is not ready for pickup.")
        sub_id = str(row.pop("submission_id"))
        _sync_submission_status(db, sub_id, now_iso)
        db.execute(
            """INSERT INTO audit_events
                   (member_id, event_type, entity_type, entity_id, created_at)
               VALUES (?, 'picked_up', 'part', ?, ?)""",
            (operator["id"], part_id_str, now_iso),
        )
    return row


@router.post("/operator/printers/{printer_id}/maintenance")
def take_offline(
    printer_id: str,
    payload: MaintenanceRequest,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    now_iso = _utc_iso()
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        existing = _dict_one(
            db.execute(
                """SELECT id, printer_id, command_type, status
                   FROM printer_commands
                   WHERE idempotency_key = ?""",
                (payload.idempotency_key,),
            )
        )
        if existing:
            if (
                existing["printer_id"] != printer_id
                or existing["command_type"] != "offline"
            ):
                raise HTTPException(
                    409,
                    "This idempotency key was already used for a different printer command.",
                )
            return {
                "printer_id": printer_id,
                "state": "maintenance",
                "command": {"id": existing["id"], "status": existing["status"]},
            }
        printer = _dict_one(
            db.execute(
                """UPDATE printers
                   SET status = 'maintenance',
                       held = 1,
                       version = version + 1,
                       updated_at = ?
                   WHERE id = ?
                   RETURNING id, status AS state, version""",
                (now_iso, printer_id),
            )
        )
        if not printer:
            raise HTTPException(404, "Printer not found.")
        command = _dict_one(
            db.execute(
                """INSERT INTO printer_commands
                       (id, printer_id, command_type, status, idempotency_key, payload, created_at)
                   VALUES (?, ?, 'offline', 'pending', ?, ?, ?)
                   RETURNING id, status""",
                (
                    str(uuid4()),
                    printer_id,
                    payload.idempotency_key,
                    json.dumps({"reason": payload.reason}),
                    now_iso,
                ),
            )
        )
        db.execute(
            """INSERT INTO audit_events
                   (member_id, event_type, entity_type, entity_id, details, created_at)
               VALUES (?, 'printer_maintenance', 'printer', ?, ?, ?)""",
            (
                operator["id"],
                printer_id,
                json.dumps({"reason": payload.reason}),
                now_iso,
            ),
        )
    return {**printer, "command": command}


@router.post("/operator/printers/{printer_id}/cancel")
def cancel_active_print(
    printer_id: str,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
    background_tasks: BackgroundTasks,
    payload: CancelPrintRequest | None = None,
) -> dict[str, Any]:
    from .printer_gateway import dispatch_command, load_connection_spec
    from .printers.base import (
        PrinterAuthError,
        PrinterCommandError,
        PrinterConfigError,
        PrinterUnavailableError,
    )

    reason = (payload.reason if payload and payload.reason else None) or "Canceled by operator"
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        printer = _dict_one(
            db.execute(
                "SELECT id, name, status, active_batch_id FROM printers WHERE id = ?",
                (printer_id,),
            )
        )
        if printer is None:
            raise HTTPException(404, "Printer not found.")
        active_batch = _dict_one(
            db.execute(
                """SELECT id, state
                   FROM dispatch_batches
                   WHERE printer_id = ?
                     AND state IN ('claimed', 'dispatch_pending', 'printing')
                   ORDER BY updated_at DESC
                   LIMIT 1""",
                (printer_id,),
            )
        )
        batch_id: str | None = None
        if printer["active_batch_id"]:
            linked = _dict_one(
                db.execute(
                    """SELECT id, state
                       FROM dispatch_batches
                       WHERE id = ? AND state IN ('claimed', 'dispatch_pending', 'printing')""",
                    (printer["active_batch_id"],),
                )
            )
            if linked is not None:
                batch_id = str(linked["id"])
        if batch_id is None and active_batch is not None:
            batch_id = str(active_batch["id"])

        is_printing = printer["status"] in ("printing", "dispatch_pending") or batch_id is not None
        if not is_printing:
            raise HTTPException(409, "No print is currently active on this printer.")

    spec = load_connection_spec(printer_id, db_url, auth_token=auth_token)
    if spec is not None:
        try:
            dispatch_command(
                printer_id,
                "cancel",
                {"reason": reason},
                db_url,
                auth_token=auth_token,
            )
        except PrinterCommandError as exc:
            LOG.warning("Printer %s had no active hardware job during cancel: %s", printer_id, exc)
        except (PrinterAuthError, PrinterConfigError, PrinterUnavailableError) as exc:
            LOG.warning("Could not cancel print on printer %s: %s", printer_id, exc)
            raise HTTPException(
                502,
                "Could not cancel print on printer. Check the printer connection and try again.",
            ) from exc

    now_iso = _utc_iso()
    with open_db(db_url, auth_token=auth_token) as db:
        db.execute(
            """UPDATE printers
               SET status = 'available',
                   bed_clear = 0,
                   held = 0,
                   active_batch_id = NULL,
                   progress_pct = NULL,
                   version = version + 1,
                   updated_at = ?
               WHERE id = ?""",
            (now_iso, printer_id),
        )
        if batch_id is not None:
            db.execute(
                """UPDATE dispatch_batches
                   SET state = 'canceled',
                       failure_reason = ?,
                       finished_at = COALESCE(finished_at, ?),
                       version = version + 1,
                       updated_at = ?
                   WHERE id = ? AND state IN ('claimed', 'dispatch_pending', 'printing')""",
                (reason, now_iso, now_iso, batch_id),
            )
            affected_rows = _dicts(
                db.execute(
                    """SELECT DISTINCT p.id AS part_id, p.submission_id
                       FROM dispatch_batch_items i
                       JOIN print_submission_parts p ON p.id = i.part_id
                       WHERE i.batch_id = ?""",
                    (batch_id,),
                )
            )
            part_ids = [str(row["part_id"]) for row in affected_rows]
            submission_ids = sorted({str(row["submission_id"]) for row in affected_rows})
            if part_ids:
                placeholders = ",".join("?" for _ in part_ids)
                db.execute(
                    f"""UPDATE print_submission_parts
                        SET lifecycle_status = 'canceled',
                            version = version + 1,
                            updated_at = ?
                        WHERE id IN ({placeholders})
                          AND lifecycle_status IN ('submitted', 'slicing', 'queued', 'printing', 'requeued')""",
                    (now_iso, *part_ids),
                )
            for sub_id in submission_ids:
                _sync_submission_status(db, sub_id, now_iso)
            for pid in part_ids:
                db.execute(
                    """INSERT INTO notification_outbox
                           (id, part_id, event_type, payload, created_at)
                       VALUES (?, ?, 'print_canceled', ?, ?)""",
                    (
                        str(uuid4()),
                        pid,
                        json.dumps({"reason": reason}),
                        now_iso,
                    ),
                )
        db.execute(
            """INSERT INTO audit_events
                   (member_id, event_type, entity_type, entity_id, details, created_at)
               VALUES (?, 'print_canceled', 'printer', ?, ?, ?)""",
            (
                operator["id"],
                printer_id,
                json.dumps({"batch_id": batch_id, "reason": reason}),
                now_iso,
            ),
        )
        rows = _printer_rows(db, printer_id)
        updated_printer = rows[0] if rows else None
    from .email_service import flush_notification_outbox

    background_tasks.add_task(flush_notification_outbox, db_url, auth_token)
    return {"ok": True, "printer": updated_printer, "canceled_batch_id": batch_id}


@router.post("/operator/printers/{printer_id}/confirm-bed-clear")
def confirm_bed_clear(
    printer_id: str,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
    background_tasks: BackgroundTasks,
    payload: ConfirmBedClearRequest | None = None,
) -> dict[str, Any]:
    db_url, auth_token = _database_config(request)
    now_iso = _utc_iso()
    with open_db(db_url, auth_token=auth_token) as db:
        printer = _dict_one(
            db.execute(
                """SELECT id, status, held, bed_clear, active_batch_id
                   FROM printers WHERE id = ?""",
                (printer_id,),
            )
        )
        if printer is None:
            raise HTTPException(404, "Printer not found.")
        if printer["status"] in ("printing", "dispatch_pending"):
            raise HTTPException(
                409,
                "Cancel or finish the active print before confirming the bed is clear.",
            )
        if printer["active_batch_id"] is not None:
            raise HTTPException(
                409,
                "Complete the guided plate clearance task for the active plate first.",
            )
        db.execute(
            """UPDATE printers
               SET bed_clear = 1,
                   bed_cleared_by = ?,
                   bed_cleared_at = ?,
                   held = 0,
                   status = CASE
                       WHEN status IN ('finished_needs_clearing', 'held') THEN 'available'
                       ELSE status
                   END,
                   version = version + 1,
                   updated_at = ?
               WHERE id = ?""",
            (operator["id"], now_iso, now_iso, printer_id),
        )
        db.execute(
            """INSERT INTO audit_events
                   (member_id, event_type, entity_type, entity_id, details, created_at)
               VALUES (?, 'bed_cleared_standalone', 'printer', ?, ?, ?)""",
            (
                operator["id"],
                printer_id,
                json.dumps(
                    {
                        "previous_status": printer["status"],
                        "previous_bed_clear": bool(printer["bed_clear"]),
                    }
                ),
                now_iso,
            ),
        )
        updated = _printer_rows(db, printer_id)[0]

    should_dispatch = payload.dispatch_next if payload is not None else True
    if should_dispatch and updated["state"] == "available":
        from . import dispatch_worker

        background_tasks.add_task(
            dispatch_worker.schedule_and_dispatch_printers,
            db_url,
            auth_token=auth_token,
        )
    return updated


def _require_printer(db, printer_id: str) -> None:
    if not db.execute("SELECT 1 FROM printers WHERE id = ?", (printer_id,)).fetchone():
        raise HTTPException(404, "Printer not found.")


@router.get("/operator/printers/{printer_id}/connection")
def get_printer_connection(
    printer_id: str,
    request: Request,
    _: Annotated[dict[str, Any], Depends(current_operator)],
) -> dict[str, Any]:
    from .printer_gateway import load_connection_spec, redact_connection_spec

    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        _require_printer(db, printer_id)
    spec = load_connection_spec(
        printer_id, db_url, auth_token=auth_token, include_disabled=True
    )
    if spec is None:
        return {"configured": False, "printer_id": printer_id}
    return {"configured": True, **redact_connection_spec(spec)}


@router.put("/operator/printers/{printer_id}/connection")
def put_printer_connection(
    printer_id: str,
    payload: PrinterConnectionRequest,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    from .printer_gateway import redact_connection_spec, upsert_connection_spec
    from .printers.base import PrinterConfigError, PrinterConnectionSpec

    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        _require_printer(db, printer_id)
    spec = PrinterConnectionSpec(
        printer_id=printer_id,
        provider=payload.provider,
        transport=payload.transport,
        config=payload.config,
        credentials=payload.credentials,
        enabled=payload.enabled,
    )
    try:
        saved = upsert_connection_spec(
            spec,
            db_url,
            auth_token=auth_token,
            preserve_credentials=payload.preserve_credentials,
        )
    except PrinterConfigError as error:
        raise HTTPException(422, str(error)) from error

    now_iso = _utc_iso()
    with open_db(db_url, auth_token=auth_token) as db:
        db.execute(
            """INSERT INTO audit_events
                   (member_id, event_type, entity_type, entity_id, details, created_at)
               VALUES (?, 'printer_connection_updated', 'printer', ?, ?, ?)""",
            (
                operator["id"],
                printer_id,
                json.dumps(
                    {
                        "provider": saved.provider,
                        "transport": saved.transport,
                        "enabled": saved.enabled,
                    }
                ),
                now_iso,
            ),
        )
    return {"configured": True, **redact_connection_spec(saved)}


@router.delete("/operator/printers/{printer_id}/connection")
def delete_printer_connection(
    printer_id: str,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    from .printer_gateway import delete_connection_spec

    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        _require_printer(db, printer_id)
    deleted = delete_connection_spec(printer_id, db_url, auth_token=auth_token)
    if deleted:
        now_iso = _utc_iso()
        with open_db(db_url, auth_token=auth_token) as db:
            db.execute(
                """INSERT INTO audit_events
                       (member_id, event_type, entity_type, entity_id, details, created_at)
                   VALUES (?, 'printer_connection_deleted', 'printer', ?, ?, ?)""",
                (operator["id"], printer_id, json.dumps({}), now_iso),
            )
    return {"ok": True, "deleted": deleted}


@router.post("/operator/printers/{printer_id}/refresh")
def refresh_printer_endpoint(
    printer_id: str,
    request: Request,
    _: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    from .printer_gateway import refresh_printer

    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        _require_printer(db, printer_id)
    telemetry = refresh_printer(printer_id, db_url, auth_token=auth_token)
    with open_db(db_url, auth_token=auth_token) as db:
        rows = _printer_rows(db, printer_id)
        printer = rows[0] if rows else None
    return {"refreshed": telemetry is not None, "printer": printer}


@router.post("/operator/printers/{printer_id}/dispatch-pending")
def dispatch_pending_endpoint(
    printer_id: str,
    request: Request,
    _: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    from .printer_gateway import dispatch_pending_commands

    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        _require_printer(db, printer_id)
    results = dispatch_pending_commands(printer_id, db_url, auth_token=auth_token)
    return {"printer_id": printer_id, "results": results}


@router.patch("/operator/printers/{printer_id}/camera")
def update_printer_camera(
    printer_id: str,
    payload: PrinterCameraRequest,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    from .printers import (
        PrinterConfigError,
        redact_url_credentials,
        validate_camera_url,
    )

    camera_url: str | None = None
    if isinstance(payload.camera_stream_url, str) and payload.camera_stream_url.strip():
        try:
            camera_url = validate_camera_url(payload.camera_stream_url)
        except PrinterConfigError as error:
            raise HTTPException(422, str(error)) from error

    db_url, auth_token = _database_config(request)
    now_iso = _utc_iso()
    with open_db(db_url, auth_token=auth_token) as db:
        _require_printer(db, printer_id)
        row = db.execute(
            "SELECT camera_stream_url FROM printers WHERE id = ?",
            (printer_id,),
        ).fetchone()
        existing_url = row[0] if row is not None and isinstance(row[0], str) else None
        if existing_url and camera_url is not None and camera_url == redact_url_credentials(existing_url):
            # The UI pre-fills the redacted URL; keep the stored credentials.
            camera_url = existing_url
        redacted = redact_url_credentials(camera_url)
        db.execute(
            """UPDATE printers
               SET camera_stream_url = ?, version = version + 1, updated_at = ?
               WHERE id = ?""",
            (camera_url, now_iso, printer_id),
        )
        db.execute(
            """INSERT INTO audit_events
                   (member_id, event_type, entity_type, entity_id, details, created_at)
               VALUES (?, 'printer_camera_updated', 'printer', ?, ?, ?)""",
            (
                operator["id"],
                printer_id,
                json.dumps({"camera_stream_url": redacted}),
                now_iso,
            ),
        )
    return {"printer_id": printer_id, "camera_stream_url": redacted}


@router.get("/operator/printers/{printer_id}/camera/snapshot")
def printer_camera_snapshot(
    printer_id: str,
    request: Request,
    _: Annotated[dict[str, Any], Depends(current_operator)],
) -> Response:
    from .printer_gateway import fetch_printer_camera_snapshot
    from .printers import (
        PrinterAuthError,
        PrinterCommandError,
        PrinterConfigError,
        PrinterUnavailableError,
    )

    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        _require_printer(db, printer_id)
    try:
        frame = fetch_printer_camera_snapshot(printer_id, db_url, auth_token=auth_token)
    except PrinterConfigError as error:
        raise HTTPException(422, str(error)) from error
    except (PrinterAuthError, PrinterUnavailableError, PrinterCommandError) as error:
        raise HTTPException(502, str(error)) from error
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


@router.post("/operator/bambu-cloud/login")
def bambu_cloud_login(
    payload: BambuCloudLoginRequest,
    _: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    from .printers import (
        BambuCloudClient,
        PrinterAuthError,
        PrinterConfigError,
        PrinterUnavailableError,
    )

    try:
        with BambuCloudClient(region=payload.region) as client:
            if payload.request_code:
                client.request_email_code(payload.email)
                return {"status": "code_sent"}
            res = client.login(
                payload.email,
                payload.password or "",
                code=payload.code,
            )
            if res.get("status") == "authenticated":
                devices = client.list_bind_devices(res["access_token"])
                return {**res, "devices": devices}
            return res
    except PrinterConfigError as error:
        raise HTTPException(422, str(error)) from error
    except PrinterAuthError as error:
        raise HTTPException(401, str(error)) from error
    except PrinterUnavailableError as error:
        raise HTTPException(502, str(error)) from error


@router.post("/operator/bambu-cloud/devices")
def bambu_cloud_devices(
    payload: BambuCloudDevicesRequest,
    _: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    from .printers import (
        BambuCloudClient,
        PrinterAuthError,
        PrinterConfigError,
        PrinterUnavailableError,
    )

    try:
        with BambuCloudClient(region=payload.region) as client:
            uid = client.get_uid(payload.access_token)
            devices = client.list_bind_devices(payload.access_token)
            return {"uid": uid, "devices": devices}
    except PrinterConfigError as error:
        raise HTTPException(422, str(error)) from error
    except PrinterAuthError as error:
        raise HTTPException(401, str(error)) from error
    except PrinterUnavailableError as error:
        raise HTTPException(502, str(error)) from error


@router.post("/edge/printers/{printer_id}/telemetry")
def update_telemetry(
    printer_id: str,
    payload: EdgeTelemetryRequest,
    request: Request,
    _: Annotated[None, Depends(edge_authorized)],
    background_tasks: BackgroundTasks,
) -> dict[str, Any]:
    if len(json.dumps(payload.telemetry)) > 32_000:
        raise HTTPException(413, "Telemetry payload is too large.")
    now_iso = _utc_iso()
    batch_id = str(payload.current_plate_id) if payload.current_plate_id else None
    nozzle_c = payload.telemetry.get("nozzle_c")
    bed_c = payload.telemetry.get("bed_c")
    progress = payload.telemetry.get("progress_pct")
    nozzle_val = float(nozzle_c) if isinstance(nozzle_c, (int, float)) and not isinstance(nozzle_c, bool) else None
    bed_val = float(bed_c) if isinstance(bed_c, (int, float)) and not isinstance(bed_c, bool) else None
    progress_val = float(progress) if isinstance(progress, (int, float)) and not isinstance(progress, bool) else None
    from .printers.base import normalize_filament_name

    telemetry_material = normalize_filament_name(payload.telemetry.get("loaded_material"))
    telemetry_color = normalize_filament_name(payload.telemetry.get("loaded_color"))

    db_url, auth_token = _database_config(request)
    now_dt = datetime.now(UTC)
    now_iso = _utc_iso(now_dt)
    with open_db(db_url, auth_token=auth_token) as db:
        printer_row = db.execute(
            "SELECT active_batch_id, status FROM printers WHERE id = ?",
            (printer_id,),
        ).fetchone()
        if printer_row is None:
            raise HTTPException(404, "Printer not found.")
        existing_active_batch_id, prev_printer_status = printer_row[0], printer_row[1]
        inserted = db.execute(
            """INSERT INTO edge_events (event_id, printer_id, payload, received_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT (event_id) DO NOTHING
               RETURNING event_id""",
            (
                payload.event_id,
                printer_id,
                json.dumps(payload.model_dump(mode="json")),
                now_iso,
            ),
        ).fetchone()
        if not inserted:
            return {
                "printer_id": printer_id,
                "state": payload.state,
                "idempotent_replay": True,
            }

        effective_batch_id = batch_id if batch_id is not None else existing_active_batch_id
        effective_state = payload.state
        active_batch = None
        if existing_active_batch_id:
            active_batch = db.execute(
                """SELECT state, started_at
                   FROM dispatch_batches
                   WHERE id = ? AND printer_id = ?""",
                (existing_active_batch_id, printer_id),
            ).fetchone()
        if active_batch is not None and active_batch[0] in ("dispatch_pending", "printing", "awaiting_clearance"):
            batch_state, started_at = active_batch[0], active_batch[1]
            # Never clear active_batch_id while a batch is dispatch_pending, printing, or awaiting clearance.
            if batch_id is None:
                effective_batch_id = existing_active_batch_id
            if payload.state == "available":
                if batch_state == "awaiting_clearance":
                    effective_state = "finished_needs_clearing"
                    effective_batch_id = existing_active_batch_id
                elif batch_state == "dispatch_pending":
                    effective_state = "dispatch_pending"
                    effective_batch_id = existing_active_batch_id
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
                    else:
                        effective_state = "printing"
                    effective_batch_id = existing_active_batch_id

        printer = _dict_one(
            db.execute(
                """UPDATE printers
                   SET status = CASE WHEN status = 'maintenance' OR (status = 'held' AND held = 1)
                                     THEN status ELSE ? END,
                       active_batch_id = ?,
                       relay_connected = 1,
                       telemetry = ?,
                       nozzle_temp_c = COALESCE(?, nozzle_temp_c),
                       bed_temp_c = COALESCE(?, bed_temp_c),
                       progress_pct = COALESCE(?, progress_pct),
                       loaded_material = COALESCE(?, loaded_material),
                       loaded_color = COALESCE(?, loaded_color),
                       last_telemetry_at = ?,
                       bed_clear = CASE
                           WHEN ? = 'finished_needs_clearing' THEN 0
                           ELSE bed_clear
                       END,
                       version = version + 1,
                       updated_at = ?
                   WHERE id = ?
                   RETURNING id, status AS state, version""",
                (
                    effective_state,
                    effective_batch_id,
                    json.dumps(payload.telemetry),
                    nozzle_val,
                    bed_val,
                    progress_val,
                    telemetry_material,
                    telemetry_color,
                    now_iso,
                    effective_state,
                    now_iso,
                    printer_id,
                ),
            )
        )
        printing_started = False
        if effective_batch_id and effective_state == "printing":
            transitioned = db.execute(
                """UPDATE dispatch_batches
                   SET state = 'printing',
                       started_at = COALESCE(started_at, ?),
                       version = version + 1,
                       updated_at = ?
                   WHERE id = ?
                     AND printer_id = ?
                     AND state IN ('ready', 'claimed', 'dispatch_pending')
                   RETURNING id""",
                (now_iso, now_iso, effective_batch_id, printer_id),
            ).fetchone()
            if transitioned is not None:
                from .email_service import enqueue_printing_notifications

                printing_started = (
                    enqueue_printing_notifications(db, effective_batch_id, now_iso) > 0
                )
        elif effective_batch_id and effective_state == "finished_needs_clearing":
            db.execute(
                """UPDATE dispatch_batches
                   SET state = 'awaiting_clearance',
                       finished_at = COALESCE(finished_at, ?),
                       version = version + 1,
                       updated_at = ?
                   WHERE id = ?
                     AND printer_id = ?
                     AND state IN ('dispatch_pending', 'printing')""",
                (now_iso, now_iso, effective_batch_id, printer_id),
            )
            db.execute(
                """UPDATE print_submission_parts
                   SET lifecycle_status = 'awaiting_clearance',
                       version = version + 1,
                       updated_at = ?
                   WHERE id IN (
                       SELECT part_id FROM dispatch_batch_items WHERE batch_id = ?
                   )
                     AND lifecycle_status IN ('submitted', 'queued', 'printing')""",
                (now_iso, effective_batch_id),
            )
    if printing_started:
        from .email_service import flush_notification_outbox

        background_tasks.add_task(flush_notification_outbox, db_url, auth_token)
    return printer or {}


@router.get("/edge/printers/{printer_id}/commands")
def pending_commands(
    printer_id: str,
    request: Request,
    _: Annotated[None, Depends(edge_authorized)],
) -> dict[str, Any]:
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        commands = _dicts(
            db.execute(
                APPROVED_BATCHES_CTE + """SELECT id, batch_id AS plate_id, command_type, payload, created_at
                   FROM printer_commands
                   WHERE printer_id = ? AND status = 'pending'
                     AND (lower(trim(command_type)) NOT IN ('dispatch', 'start', 'start_next')
                          OR batch_id IN (SELECT batch_id FROM approved_batch_items))
                   ORDER BY created_at
                   LIMIT 20""",
                (printer_id,),
            )
        )
    for command in commands:
        command["payload"] = _json_load(command["payload"], {})
    return {"commands": commands}


@router.post("/edge/commands/{command_id}/ack")
def acknowledge_command(
    command_id: UUID,
    payload: CommandAckRequest,
    request: Request,
    _: Annotated[None, Depends(edge_authorized)],
) -> dict[str, Any]:
    now_iso = _utc_iso()
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        command = _dict_one(
            db.execute(
                """UPDATE printer_commands
                   SET status = ?,
                       acknowledged_at = CASE
                           WHEN ? = 'acknowledged' THEN ?
                           ELSE NULL
                       END
                   WHERE id = ? AND status = 'pending'
                   RETURNING id, printer_id, status""",
                (payload.status, payload.status, now_iso, str(command_id)),
            )
        )
    if not command:
        raise HTTPException(404, "Pending command not found.")
    return command
