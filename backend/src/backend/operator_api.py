"""Authenticated operator APIs for printer monitoring and safe plate clearance."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, Response
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

SESSION_COOKIE = "printhive_operator"
CSRF_COOKIE = "printhive_csrf"
SESSION_HOURS = 8

router = APIRouter(prefix="/api", tags=["operator"])


def hash_password(password: str) -> str:
    """Create a salted scrypt password hash for a locally provisioned operator."""

    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32
    )
    return "scrypt$16384$8$1$" + base64.urlsafe_b64encode(salt).decode() + "$" + base64.urlsafe_b64encode(derived).decode()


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
        return hmac.compare_digest(actual, base64.urlsafe_b64decode(expected.encode()))
    except (ValueError, TypeError):
        return False


def _database_url(request: Request) -> str:
    value = getattr(request.app.state, "database_url", None)
    if not value:
        raise HTTPException(503, "The operator database is not configured.")
    return value


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


def _row_json(row: dict | None) -> dict | None:
    if row is None:
        return None
    return {
        key: value.isoformat() if isinstance(value, datetime) else str(value) if isinstance(value, UUID) else value
        for key, value in row.items()
    }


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


class EdgeTelemetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: Annotated[str, StringConstraints(min_length=8, max_length=200)]
    state: Literal[
        "offline", "available", "dispatch_pending", "printing",
        "finished_needs_clearing", "error", "maintenance", "held"
    ]
    current_plate_id: UUID | None = None
    telemetry: dict[str, float | int | str | bool | None] = Field(default_factory=dict)


class CommandAckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["acknowledged", "failed"]


def edge_authorized(authorization: Annotated[str | None, Header()] = None) -> None:
    expected = os.environ.get("EDGE_RELAY_TOKEN")
    if not expected or not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Edge relay authentication required.")
    if not hmac.compare_digest(authorization[7:], expected):
        raise HTTPException(401, "Invalid edge relay credentials.")


def current_operator(
    request: Request,
    token: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
) -> dict:
    if not token:
        raise HTTPException(401, "Operator sign-in required.")
    with psycopg.connect(_database_url(request), row_factory=dict_row) as db:
        operator = db.execute(
            """SELECT o.id, o.username, o.display_name, o.role, s.csrf_hash, s.expires_at
               FROM operator_sessions s JOIN operators o ON o.id = s.operator_id
               WHERE s.token_hash = %s AND s.expires_at > now() AND o.active""",
            (_digest(token),),
        ).fetchone()
    if not operator:
        raise HTTPException(401, "Operator session expired.")
    return operator


def mutation_operator(
    request: Request,
    operator: Annotated[dict, Depends(current_operator)],
    csrf_header: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
    csrf_cookie: Annotated[str | None, Cookie(alias=CSRF_COOKIE)] = None,
) -> dict:
    origin = request.headers.get("origin")
    allowed = getattr(request.app.state, "frontend_origins", ())
    if origin and origin not in allowed:
        raise HTTPException(403, "Untrusted request origin.")
    if not csrf_header or not csrf_cookie or not hmac.compare_digest(csrf_header, csrf_cookie):
        raise HTTPException(403, "CSRF validation failed.")
    if not hmac.compare_digest(_digest(csrf_header), bytes(operator["csrf_hash"])):
        raise HTTPException(403, "CSRF validation failed.")
    return operator


@router.post("/auth/operator/login")
def login(payload: LoginRequest, request: Request, response: Response) -> dict:
    with psycopg.connect(_database_url(request), row_factory=dict_row) as db:
        operator = db.execute(
            "SELECT id, username, display_name, role, password_hash FROM operators WHERE username = %s AND active",
            (payload.username,),
        ).fetchone()
        if not operator or not verify_password(payload.password, operator["password_hash"]):
            raise HTTPException(401, "Invalid operator credentials.")
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        expires = datetime.now(UTC) + timedelta(hours=SESSION_HOURS)
        db.execute(
            "INSERT INTO operator_sessions(token_hash, operator_id, csrf_hash, expires_at) VALUES (%s, %s, %s, %s)",
            (_digest(token), operator["id"], _digest(csrf), expires),
        )
    secure = os.environ.get("COOKIE_SECURE", "0") == "1"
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
            "id": str(operator["id"]),
            "username": operator["username"],
            "display_name": operator["display_name"],
            "role": operator["role"],
        },
        "expires_at": expires.isoformat(),
    }


@router.get("/auth/session")
def session(operator: Annotated[dict, Depends(current_operator)]) -> dict:
    return {
        "operator": {
            "id": str(operator["id"]),
            "username": operator["username"],
            "display_name": operator["display_name"],
            "role": operator["role"],
        },
        "expires_at": operator["expires_at"].isoformat(),
    }


@router.delete("/auth/session", status_code=204)
def logout(
    request: Request,
    response: Response,
    operator: Annotated[dict, Depends(mutation_operator)],
    token: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
) -> None:
    del operator
    if token:
        with psycopg.connect(_database_url(request)) as db:
            db.execute("DELETE FROM operator_sessions WHERE token_hash = %s", (_digest(token),))
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")


def _printer_rows(db) -> list[dict]:
    rows = db.execute(
        """SELECT id, display_name, manufacturer, build_width_mm, build_depth_mm,
                  build_height_mm, state, held, bed_cleared, relay_connected,
                  telemetry, last_telemetry_at, version
           FROM printers ORDER BY display_name"""
    ).fetchall()
    return [_row_json(row) for row in rows]


@router.get("/operator/dashboard")
def dashboard(request: Request, operator: Annotated[dict, Depends(current_operator)]) -> dict:
    with psycopg.connect(_database_url(request), row_factory=dict_row) as db:
        shift = db.execute(
            """SELECT id, starts_at, ends_at FROM staff_shifts
               WHERE starts_at <= now() AND ends_at > now()
               ORDER BY ends_at LIMIT 1"""
        ).fetchone()
        tasks = db.execute(
            """SELECT p.id, p.title, p.printer_id, p.finished_at, p.version,
                      pr.display_name AS printer_name, count(pp.part_id) AS part_count
               FROM print_plates p JOIN printers pr ON pr.id = p.printer_id
               LEFT JOIN print_plate_parts pp ON pp.plate_id = p.id
               WHERE p.status = 'awaiting_clearance'
               GROUP BY p.id, pr.display_name ORDER BY p.finished_at NULLS LAST"""
        ).fetchall()
        upcoming = db.execute(
            """SELECT id, title, printer_id, status, duration_s, started_at
               FROM print_plates WHERE status IN ('printing', 'dispatch_pending', 'planned')
               ORDER BY created_at LIMIT 6"""
        ).fetchall()
        printers = _printer_rows(db)
    return {
        "operator": {
            "id": str(operator["id"]),
            "display_name": operator["display_name"],
            "role": operator["role"],
        },
        "shift": _row_json(shift),
        "tasks": [_row_json(row) for row in tasks],
        "upcoming": [_row_json(row) for row in upcoming],
        "printers": printers,
        "server_time": datetime.now(UTC).isoformat(),
    }


@router.get("/operator/printers")
def printers(request: Request, _: Annotated[dict, Depends(current_operator)]) -> dict:
    with psycopg.connect(_database_url(request), row_factory=dict_row) as db:
        return {"printers": _printer_rows(db), "server_time": datetime.now(UTC).isoformat()}


@router.get("/operator/clearance-tasks/{plate_id}")
def clearance_task(
    plate_id: UUID, request: Request, _: Annotated[dict, Depends(current_operator)]
) -> dict:
    with psycopg.connect(_database_url(request), row_factory=dict_row) as db:
        plate = db.execute(
            """SELECT p.*, pr.display_name AS printer_name, pr.state AS printer_state,
                      pr.telemetry, pr.relay_connected
               FROM print_plates p JOIN printers pr ON pr.id = p.printer_id
               WHERE p.id = %s""",
            (plate_id,),
        ).fetchone()
        if not plate:
            raise HTTPException(404, "Clearance task not found.")
        parts = db.execute(
            """SELECT pp.part_id, pp.x_mm, pp.y_mm, pp.width_mm, pp.height_mm,
                      pp.rotated, pp.outcome, pp.failure_note, pp.cubby_code,
                      sp.filename, sp.settings, sp.lifecycle_status,
                      s.title, s.email, s.id AS submission_id
               FROM print_plate_parts pp
               JOIN print_submission_parts sp ON sp.id = pp.part_id
               JOIN print_submissions s ON s.id = sp.submission_id
               WHERE pp.plate_id = %s ORDER BY sp.position""",
            (plate_id,),
        ).fetchall()
        next_plate = db.execute(
            """SELECT id, title, duration_s, material, color FROM print_plates
               WHERE printer_id = %s AND status = 'planned' ORDER BY created_at LIMIT 1""",
            (plate["printer_id"],),
        ).fetchone()
        cubbies = [row["code"] for row in db.execute(
            "SELECT code FROM cubbies WHERE active ORDER BY code"
        ).fetchall()]
    return {
        "plate": _row_json(plate),
        "parts": [_row_json(row) for row in parts],
        "next_plate": _row_json(next_plate),
        "available_cubbies": cubbies,
    }


@router.patch("/operator/clearance-tasks/{plate_id}/parts/{part_id}")
def set_part_outcome(
    plate_id: UUID,
    part_id: UUID,
    payload: PartOutcomeRequest,
    request: Request,
    operator: Annotated[dict, Depends(mutation_operator)],
) -> dict:
    with psycopg.connect(_database_url(request), row_factory=dict_row) as db, db.transaction():
        plate = db.execute(
            "SELECT id, status, version FROM print_plates WHERE id = %s FOR UPDATE",
            (plate_id,),
        ).fetchone()
        if not plate:
            raise HTTPException(404, "Clearance task not found.")
        if plate["status"] != "awaiting_clearance":
            raise HTTPException(409, "This plate is no longer awaiting clearance.")
        if plate["version"] != payload.expected_version:
            raise HTTPException(409, "This task changed. Refresh before continuing.")
        cubby = payload.cubby_code.strip().upper() if payload.cubby_code else None
        if payload.outcome == "success" and not cubby:
            raise HTTPException(422, "Choose a pickup cubby for a successful part.")
        if cubby and not db.execute(
            "SELECT 1 FROM cubbies WHERE code = %s AND active", (cubby,)
        ).fetchone():
            raise HTTPException(422, "Choose an active pickup cubby.")
        updated = db.execute(
            """UPDATE print_plate_parts SET outcome = %s, cubby_code = %s,
                      failure_note = %s, removed_at = now()
               WHERE plate_id = %s AND part_id = %s""",
            (payload.outcome, cubby, payload.failure_note, plate_id, part_id),
        )
        if updated.rowcount != 1:
            raise HTTPException(404, "Part is not on this plate.")
        version = db.execute(
            "UPDATE print_plates SET version = version + 1 WHERE id = %s RETURNING version",
            (plate_id,),
        ).fetchone()["version"]
        db.execute(
            "INSERT INTO audit_events(operator_id, event_type, entity_type, entity_id, details) VALUES (%s, 'part_outcome', 'part', %s, %s)",
            (operator["id"], str(part_id), Jsonb({"outcome": payload.outcome, "cubby": cubby})),
        )
    return {"part_id": str(part_id), "outcome": payload.outcome, "cubby_code": cubby, "version": version}


@router.post("/operator/clearance-tasks/{plate_id}/complete")
def complete_clearance(
    plate_id: UUID,
    payload: CompleteClearanceRequest,
    request: Request,
    operator: Annotated[dict, Depends(mutation_operator)],
) -> dict:
    if not all(payload.checklist.model_dump().values()):
        raise HTTPException(422, "Complete every safety check before clearing the bed.")
    with psycopg.connect(_database_url(request), row_factory=dict_row) as db, db.transaction():
        db.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (payload.idempotency_key,),
        )
        duplicate = db.execute(
            "SELECT response FROM operator_actions WHERE idempotency_key = %s",
            (payload.idempotency_key,),
        ).fetchone()
        if duplicate:
            return {**duplicate["response"], "idempotent_replay": True}
        plate = db.execute(
            "SELECT * FROM print_plates WHERE id = %s FOR UPDATE", (plate_id,)
        ).fetchone()
        if not plate:
            raise HTTPException(404, "Clearance task not found.")
        if plate["status"] != "awaiting_clearance" or plate["version"] != payload.expected_version:
            raise HTTPException(409, "This clearance task changed. Refresh before continuing.")
        db.execute(
            "SELECT * FROM printers WHERE id = %s FOR UPDATE", (plate["printer_id"],)
        ).fetchone()
        missing = db.execute(
            "SELECT count(*) AS count FROM print_plate_parts WHERE plate_id = %s AND outcome IS NULL",
            (plate_id,),
        ).fetchone()["count"]
        if missing:
            raise HTTPException(422, "Record an outcome for every part before clearing the bed.")

        parts = db.execute(
            "SELECT part_id, outcome, cubby_code, failure_note FROM print_plate_parts WHERE plate_id = %s",
            (plate_id,),
        ).fetchall()
        for part in parts:
            if part["outcome"] == "success":
                state = "ready_for_pickup"
            elif part["outcome"] == "model":
                state = "needs_student_action"
            else:
                state = "requeued"
            db.execute(
                """UPDATE print_submission_parts SET lifecycle_status = %s,
                          current_cubby_code = %s, retry_count = retry_count + %s,
                          updated_at = now(), version = version + 1 WHERE id = %s""",
                (state, part["cubby_code"], 0 if state == "ready_for_pickup" else 1, part["part_id"]),
            )
            db.execute(
                """INSERT INTO notification_outbox(part_id, event_type, payload)
                   VALUES (%s, %s, %s)""",
                (
                    part["part_id"],
                    "ready_for_pickup" if state == "ready_for_pickup" else state,
                    Jsonb({"cubby": part["cubby_code"], "reason": part["failure_note"]}),
                ),
            )

        db.execute(
            """UPDATE print_plates SET status = 'completed', cleared_at = now(),
                      cleared_by = %s, version = version + 1 WHERE id = %s""",
            (operator["id"], plate_id),
        )

        command = None
        next_plate = None
        if payload.printer_action == "start_next":
            shift = db.execute(
                """SELECT ends_at FROM staff_shifts WHERE starts_at <= now() AND ends_at > now()
                   ORDER BY ends_at DESC LIMIT 1"""
            ).fetchone()
            if shift:
                remaining = (shift["ends_at"] - datetime.now(UTC)).total_seconds()
                next_plate = db.execute(
                    """SELECT * FROM print_plates
                       WHERE printer_id = %s AND status = 'planned' AND duration_s < %s
                       ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT 1""",
                    (plate["printer_id"], remaining),
                ).fetchone()
            if next_plate:
                db.execute(
                    "UPDATE print_plates SET status = 'dispatch_pending', version = version + 1 WHERE id = %s",
                    (next_plate["id"],),
                )
                db.execute(
                    """UPDATE printers SET state = 'dispatch_pending', bed_cleared = FALSE,
                              held = FALSE, current_plate_id = %s, version = version + 1 WHERE id = %s""",
                    (next_plate["id"], plate["printer_id"]),
                )
                command = db.execute(
                    """INSERT INTO printer_commands
                           (printer_id, plate_id, command_type, idempotency_key, payload)
                       VALUES (%s, %s, 'dispatch', %s, %s)
                       RETURNING id, printer_id, plate_id, status""",
                    (
                        plate["printer_id"],
                        next_plate["id"],
                        payload.idempotency_key,
                        Jsonb({"plate_id": str(next_plate["id"])}),
                    ),
                ).fetchone()
            else:
                db.execute(
                    "UPDATE printers SET state = 'available', bed_cleared = TRUE, held = FALSE, current_plate_id = NULL, version = version + 1 WHERE id = %s",
                    (plate["printer_id"],),
                )
        else:
            state = "held" if payload.printer_action == "hold" else "maintenance"
            command = db.execute(
                """INSERT INTO printer_commands
                       (printer_id, command_type, idempotency_key, payload)
                   VALUES (%s, %s, %s, %s) RETURNING id, printer_id, plate_id, status""",
                (
                    plate["printer_id"],
                    "hold" if state == "held" else "offline",
                    payload.idempotency_key,
                    Jsonb({"reason": "operator_clearance"}),
                ),
            ).fetchone()
            db.execute(
                """UPDATE printers SET state = %s, bed_cleared = TRUE, held = %s,
                          current_plate_id = NULL, version = version + 1 WHERE id = %s""",
                (state, state == "held", plate["printer_id"]),
            )
        db.execute(
            """INSERT INTO audit_events(operator_id, event_type, entity_type, entity_id, details)
               VALUES (%s, 'bed_cleared', 'plate', %s, %s)""",
            (
                operator["id"],
                str(plate_id),
                Jsonb({"printer_action": payload.printer_action, "checklist": payload.checklist.model_dump()}),
            ),
        )
        result = {
            "task_status": "completed",
            "printer_status": "dispatch_pending" if next_plate else ("available" if payload.printer_action == "start_next" else payload.printer_action),
            "next_plate": _row_json(next_plate),
            "command": _row_json(command),
            "notifications_queued": len(parts),
        }
        db.execute(
            """INSERT INTO operator_actions
                   (idempotency_key, operator_id, action_type, entity_id, response)
               VALUES (%s, %s, 'complete_clearance', %s, %s)""",
            (payload.idempotency_key, operator["id"], str(plate_id), Jsonb(result)),
        )
    return result


@router.get("/operator/completed-prints")
def completed_prints(
    request: Request,
    _: Annotated[dict, Depends(current_operator)],
    range: Literal["today", "week"] = "today",
) -> dict:
    interval = "1 day" if range == "today" else "7 days"
    with psycopg.connect(_database_url(request), row_factory=dict_row) as db:
        rows = db.execute(
            """SELECT sp.id AS part_id, s.title, s.email, p.display_name AS printer_name,
                      pl.finished_at, pl.cleared_at, o.display_name AS cleared_by,
                      sp.current_cubby_code AS cubby_code, sp.lifecycle_status,
                      pp.outcome, pp.failure_note
               FROM print_submission_parts sp
               JOIN print_submissions s ON s.id = sp.submission_id
               LEFT JOIN print_plate_parts pp ON pp.part_id = sp.id
               LEFT JOIN print_plates pl ON pl.id = pp.plate_id
               LEFT JOIN printers p ON p.id = pl.printer_id
               LEFT JOIN operators o ON o.id = pl.cleared_by
               WHERE pl.finished_at >= now() - %s::interval
               ORDER BY pl.finished_at DESC, s.created_at DESC""",
            (interval,),
        ).fetchall()
    return {"prints": [_row_json(row) for row in rows]}


@router.post("/operator/parts/{part_id}/picked-up")
def mark_picked_up(
    part_id: UUID,
    request: Request,
    operator: Annotated[dict, Depends(mutation_operator)],
) -> dict:
    with psycopg.connect(_database_url(request), row_factory=dict_row) as db, db.transaction():
        row = db.execute(
            """UPDATE print_submission_parts SET lifecycle_status = 'picked_up',
                      updated_at = now(), version = version + 1
               WHERE id = %s AND lifecycle_status = 'ready_for_pickup'
               RETURNING id, lifecycle_status, current_cubby_code""",
            (part_id,),
        ).fetchone()
        if not row:
            raise HTTPException(409, "This part is not ready for pickup.")
        db.execute(
            "INSERT INTO audit_events(operator_id, event_type, entity_type, entity_id) VALUES (%s, 'picked_up', 'part', %s)",
            (operator["id"], str(part_id)),
        )
    return _row_json(row)


@router.post("/operator/printers/{printer_id}/maintenance")
def take_offline(
    printer_id: str,
    payload: MaintenanceRequest,
    request: Request,
    operator: Annotated[dict, Depends(mutation_operator)],
) -> dict:
    with psycopg.connect(_database_url(request), row_factory=dict_row) as db, db.transaction():
        db.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (payload.idempotency_key,),
        )
        existing = db.execute(
            "SELECT id, status FROM printer_commands WHERE idempotency_key = %s",
            (payload.idempotency_key,),
        ).fetchone()
        if existing:
            return {"printer_id": printer_id, "state": "maintenance", "command": _row_json(existing)}
        printer = db.execute(
            "UPDATE printers SET state = 'maintenance', held = TRUE, version = version + 1 WHERE id = %s RETURNING id, state, version",
            (printer_id,),
        ).fetchone()
        if not printer:
            raise HTTPException(404, "Printer not found.")
        command = db.execute(
            """INSERT INTO printer_commands(printer_id, command_type, idempotency_key, payload)
               VALUES (%s, 'offline', %s, %s) RETURNING id, status""",
            (printer_id, payload.idempotency_key, Jsonb({"reason": payload.reason})),
        ).fetchone()
        db.execute(
            "INSERT INTO audit_events(operator_id, event_type, entity_type, entity_id, details) VALUES (%s, 'printer_maintenance', 'printer', %s, %s)",
            (operator["id"], printer_id, Jsonb({"reason": payload.reason})),
        )
    return {**_row_json(printer), "command": _row_json(command)}


@router.post("/edge/printers/{printer_id}/telemetry")
def update_telemetry(
    printer_id: str,
    payload: EdgeTelemetryRequest,
    request: Request,
    _: Annotated[None, Depends(edge_authorized)],
) -> dict:
    if len(json.dumps(payload.telemetry)) > 32_000:
        raise HTTPException(413, "Telemetry payload is too large.")
    with psycopg.connect(_database_url(request), row_factory=dict_row) as db, db.transaction():
        if not db.execute("SELECT 1 FROM printers WHERE id = %s", (printer_id,)).fetchone():
            raise HTTPException(404, "Printer not found.")
        inserted = db.execute(
            """INSERT INTO edge_events(event_id, printer_id, payload)
               VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING event_id""",
            (payload.event_id, printer_id, Jsonb(payload.model_dump(mode="json"))),
        ).fetchone()
        if not inserted:
            return {"printer_id": printer_id, "state": payload.state, "idempotent_replay": True}
        printer = db.execute(
            """UPDATE printers SET state = %s, current_plate_id = %s,
                      relay_connected = TRUE, telemetry = %s, last_telemetry_at = now(),
                      bed_cleared = CASE WHEN %s IN ('available', 'held', 'maintenance')
                                         THEN TRUE ELSE bed_cleared END,
                      version = version + 1
               WHERE id = %s RETURNING id, state, version""",
            (
                payload.state,
                payload.current_plate_id,
                Jsonb(payload.telemetry),
                payload.state,
                printer_id,
            ),
        ).fetchone()
        if payload.current_plate_id and payload.state == "printing":
            db.execute(
                """UPDATE print_plates SET status = 'printing', started_at = COALESCE(started_at, now()),
                          version = version + 1
                   WHERE id = %s AND printer_id = %s AND status IN ('planned', 'dispatch_pending')""",
                (payload.current_plate_id, printer_id),
            )
        elif payload.current_plate_id and payload.state == "finished_needs_clearing":
            db.execute(
                """UPDATE print_plates SET status = 'awaiting_clearance', finished_at = COALESCE(finished_at, now()),
                          version = version + 1
                   WHERE id = %s AND printer_id = %s AND status IN ('dispatch_pending', 'printing')""",
                (payload.current_plate_id, printer_id),
            )
    return _row_json(printer)


@router.get("/edge/printers/{printer_id}/commands")
def pending_commands(
    printer_id: str,
    request: Request,
    _: Annotated[None, Depends(edge_authorized)],
) -> dict:
    with psycopg.connect(_database_url(request), row_factory=dict_row) as db:
        commands = db.execute(
            """SELECT id, plate_id, command_type, payload, created_at
               FROM printer_commands WHERE printer_id = %s AND status = 'pending'
               ORDER BY created_at LIMIT 20""",
            (printer_id,),
        ).fetchall()
    return {"commands": [_row_json(command) for command in commands]}


@router.post("/edge/commands/{command_id}/ack")
def acknowledge_command(
    command_id: UUID,
    payload: CommandAckRequest,
    request: Request,
    _: Annotated[None, Depends(edge_authorized)],
) -> dict:
    with psycopg.connect(_database_url(request), row_factory=dict_row) as db:
        command = db.execute(
            """UPDATE printer_commands SET status = %s,
                      acknowledged_at = CASE WHEN %s = 'acknowledged' THEN now() ELSE NULL END
               WHERE id = %s AND status = 'pending' RETURNING id, printer_id, status""",
            (payload.status, payload.status, command_id),
        ).fetchone()
    if not command:
        raise HTTPException(404, "Pending command not found.")
    return _row_json(command)
