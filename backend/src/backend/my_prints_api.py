"""Read endpoint for student print lifecycle tracking on /my-prints."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Cookie, Header, HTTPException, Request, Response

from .db import open_db
from .member_auth import get_current_member
from .operator_api import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    _database_config,
    _dict_one,
    _dicts,
    _digest_hex,
    _json_load,
    _utc_iso,
)

router = APIRouter(prefix="/api", tags=["my-prints"])

_MAX_QUERY_IDS = 25
_MAX_PRINTS = 50
_PROFILE_LABELS = {
    "draft": "Draft",
    "standard": "Standard",
    "high_strength": "High Strength",
}


def _parse_ids(raw: str | None) -> list[str]:
    if not raw:
        return []
    parsed: list[str] = []
    seen: set[str] = set()
    for token in raw.split(","):
        candidate = token.strip()
        if not candidate:
            continue
        try:
            normalized = str(UUID(candidate))
        except ValueError:
            continue
        if normalized not in seen:
            seen.add(normalized)
            parsed.append(normalized)
        if len(parsed) >= _MAX_QUERY_IDS:
            break
    return parsed


def _member_identity(db, token: str | None) -> tuple[str | None, list[str]]:
    if not token:
        return None, []
    row = _dict_one(
        db.execute(
            """SELECT m.id AS member_id,
                      m.contact_email AS contact_email,
                      mi.verified_email AS verified_email
               FROM member_sessions s
               JOIN member_identities mi
                 ON mi.provider = s.provider AND mi.subject = s.subject
               JOIN members m
                 ON m.id = mi.member_id
               WHERE s.token_hash = ?
                 AND s.expires_at > ?
                 AND mi.active = 1
                 AND (
                     s.provider = 'purduehackers'
                     OR s.organizer = 1
                     OR EXISTS (
                         SELECT 1 FROM hive_whitelist w WHERE w.email = s.subject
                     )
                 )""",
            (_digest_hex(token), _utc_iso()),
        )
    )
    if row is None:
        return None, []
    member_id = row["member_id"]
    emails: set[str] = set()
    for val in (row["contact_email"], row["verified_email"]):
        if isinstance(val, str) and val.strip():
            emails.add(val.strip().lower())
    extra_rows = db.execute(
        "SELECT email FROM member_emails WHERE member_id = ?", (member_id,)
    ).fetchall()
    for extra in extra_rows:
        if isinstance(extra[0], str) and extra[0].strip():
            emails.add(extra[0].strip().lower())
    return member_id, sorted(emails)


def _printer_progress(batch_row: dict[str, Any] | None) -> int:
    if not batch_row:
        return 0
    pct = batch_row.get("progress_pct")
    if pct is None:
        telemetry = _json_load(batch_row.get("telemetry"), default={})
        if isinstance(telemetry, dict):
            pct = telemetry.get("progress_pct")
            if pct is None:
                pct = telemetry.get("progress")
    if pct is None:
        return 0
    try:
        numeric = float(pct)
    except (TypeError, ValueError):
        return 0
    return max(0, min(100, round(numeric)))


def _derive_slice_summary(
    parts: list[dict[str, Any]], slices: list[dict[str, Any]]
) -> tuple[str | None, str | None, int | None]:
    if not slices:
        return None, None, None

    by_part: dict[str, list[dict[str, Any]]] = {}
    for row in slices:
        by_part.setdefault(row["part_id"], []).append(row)

    slice_error: str | None = None
    any_failed = False
    any_processing = False
    completed_parts = 0
    total_duration_s = 0.0
    have_duration = bool(parts)

    for part in parts:
        part_rows = by_part.get(part["id"], [])
        if any(r["status"] == "failed" for r in part_rows):
            any_failed = True
            if slice_error is None:
                err_row = next(
                    (r for r in part_rows if r["status"] == "failed" and r.get("error")),
                    None,
                )
                if err_row:
                    slice_error = err_row["error"]
        elif any(r["status"] == "processing" for r in part_rows):
            any_processing = True

        completed_row = next(
            (r for r in part_rows if r["status"] == "completed"), None
        )
        if completed_row is not None:
            completed_parts += 1
            dur = completed_row.get("duration_s")
            if isinstance(dur, (int, float)) and dur > 0:
                total_duration_s += float(dur) * int(part.get("copies") or 1)
            else:
                have_duration = False
        else:
            have_duration = False

    if any_failed:
        return "failed", slice_error, None
    if any_processing:
        return "processing", None, None
    if parts and completed_parts == len(parts):
        return "ready", None, round(total_duration_s) if have_duration else None
    return "pending", None, None


def _build_print_record(db, sub: dict[str, Any]) -> dict[str, Any]:
    parts = _dicts(
        db.execute(
            """SELECT id, profile, material, color, copies, lifecycle_status, current_cubby_code
               FROM print_submission_parts
               WHERE submission_id = ?
               ORDER BY position ASC""",
            (sub["id"],),
        )
    )
    part_ids = [part["id"] for part in parts]
    slices: list[dict[str, Any]] = []
    batch_rows: list[dict[str, Any]] = []

    if part_ids:
        placeholders = ",".join("?" for _ in part_ids)
        slices = _dicts(
            db.execute(
                f"""SELECT part_id, status, duration_s, error, updated_at
                    FROM part_slices
                    WHERE part_id IN ({placeholders})
                    ORDER BY updated_at DESC""",
                tuple(part_ids),
            )
        )
        batch_rows = _dicts(
            db.execute(
                f"""SELECT b.state AS batch_state,
                           b.duration_s AS batch_duration_s,
                           b.started_at AS started_at,
                           b.finished_at AS finished_at,
                           b.updated_at AS batch_updated_at,
                           i.outcome AS outcome,
                           i.cubby_code AS item_cubby,
                           p.name AS printer_name,
                           p.status AS printer_status,
                           p.progress_pct AS progress_pct,
                           p.nozzle_temp_c,
                           p.bed_temp_c,
                           p.telemetry AS telemetry
                    FROM dispatch_batch_items i
                    JOIN dispatch_batches b ON b.id = i.batch_id
                    LEFT JOIN printers p ON p.id = b.printer_id
                    WHERE i.part_id IN ({placeholders})
                    ORDER BY b.updated_at DESC""",
                tuple(part_ids),
            )
        )

    slice_status, slice_error, est_duration_seconds = _derive_slice_summary(
        parts, slices
    )
    latest_batch = batch_rows[0] if batch_rows else None
    active_batch_for_eta = next(
        (
            b
            for b in batch_rows
            if b["batch_state"] not in {"failed", "canceled"}
            and isinstance(b.get("batch_duration_s"), (int, float))
            and float(b["batch_duration_s"]) > 0
        ),
        None,
    )
    if active_batch_for_eta is not None:
        est_duration_seconds = round(float(active_batch_for_eta["batch_duration_s"]))

    cubby = sub.get("cubby") or ""
    if not cubby:
        cubby = next(
            (p["current_cubby_code"] for p in parts if p.get("current_cubby_code")),
            "",
        )
    if not cubby:
        cubby = next(
            (b["item_cubby"] for b in batch_rows if b.get("item_cubby")),
            "",
        )

    part_statuses = {str(p.get("lifecycle_status") or "submitted") for p in parts}
    raw_status = sub["status"]
    approval_status = sub.get("approval_status") or "pending"
    if approval_status == "rejected" or raw_status == "canceled" or (part_statuses and part_statuses == {"canceled"}):
        effective_status = "canceled"
    elif raw_status == "picked_up" or (
        part_statuses
        and part_statuses <= {"picked_up", "canceled"}
        and "picked_up" in part_statuses
    ):
        effective_status = "picked_up"
    elif any(
        b["batch_state"] in {"printing", "awaiting_clearance"} for b in batch_rows
    ):
        effective_status = "printing"
    elif (
        part_statuses
        and part_statuses <= {"ready_for_pickup", "picked_up", "canceled"}
        and "ready_for_pickup" in part_statuses
    ) or (
        not (part_statuses & {"requeued", "needs_student_action"})
        and any(
            b["batch_state"] in {"awaiting_clearance", "cleared", "completed"}
            and b.get("outcome") == "success"
            and (b.get("item_cubby") or cubby)
            for b in batch_rows
        )
    ):
        effective_status = "ready"
    elif "needs_student_action" in part_statuses and not (
        part_statuses & {"submitted", "slicing", "queued", "requeued", "printing"}
    ) or raw_status == "failed" or slice_status == "failed":
        effective_status = "failed"
    elif slice_status == "processing":
        effective_status = "slicing"
    elif slice_status == "ready" or (part_statuses & {"queued", "requeued"}):
        effective_status = "queued"
    else:
        effective_status = raw_status

    printer_name = (
        latest_batch["printer_name"]
        if latest_batch and latest_batch.get("printer_name")
        else "Pending printer assignment"
    )
    temperature_batch = latest_batch
    if effective_status in {"ready", "picked_up"}:
        progress = 100
    elif effective_status == "printing":
        printing_batch = next(
            (b for b in batch_rows if b["batch_state"] in {"printing", "awaiting_clearance"}),
            latest_batch,
        )
        temperature_batch = printing_batch
        if printing_batch and (
            printing_batch.get("batch_state") == "awaiting_clearance"
            or printing_batch.get("printer_status") == "finished_needs_clearing"
            or printing_batch.get("finished_at")
        ):
            progress = 100
        else:
            progress = _printer_progress(printing_batch)
    else:
        progress = 0

    first_part = parts[0] if parts else None
    raw_profile = first_part["profile"] if first_part else "standard"
    profile_name = _PROFILE_LABELS.get(raw_profile, raw_profile)

    return {
        "id": sub["id"],
        "title": sub["title"],
        "email": sub["email"],
        "status": effective_status,
        "slice_status": slice_status,
        "slice_error": slice_error,
        "profile_name": profile_name,
        "material": first_part["material"] if first_part else "PLA",
        "color": first_part["color"] if first_part else "black",
        "printer": printer_name,
        "cubby": cubby,
        "progress": progress,
        "nozzle_temp_c": temperature_batch["nozzle_temp_c"] if temperature_batch else None,
        "bed_temp_c": temperature_batch["bed_temp_c"] if temperature_batch else None,
        "est_duration_seconds": est_duration_seconds,
        "part_count": len(parts),
        "total_copies": sum(int(p.get("copies") or 1) for p in parts),
        "started_at": latest_batch["started_at"] if latest_batch else None,
        "finished_at": latest_batch["finished_at"] if latest_batch else None,
        "approval_status": approval_status,
        "rejection_message": sub.get("rejection_message"),
        "operator_note": sub.get("operator_note"),
        "reviewed_at": sub.get("reviewed_at"),
        "created_at": sub["created_at"],
        "updated_at": sub["updated_at"],
    }


@router.get("/my-prints")
def list_my_prints(
    request: Request,
    response: Response,
    ids: str | None = None,
    token: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "private, no-store"
    requested_ids = _parse_ids(ids)
    db_url, auth_token = _database_config(request)

    with open_db(db_url, auth_token=auth_token) as db:
        member_id, member_emails = _member_identity(db, token)
        if not member_id or (ids is not None and not requested_ids):
            return {"prints": []}

        ownership_sql = "member_id = ?"
        params: list[Any] = [member_id]
        if member_emails:
            placeholders = ",".join("?" for _ in member_emails)
            ownership_sql += f" OR (member_id IS NULL AND lower(trim(email)) IN ({placeholders}))"
            params.extend(member_emails)
        where_sql = f"({ownership_sql})"
        if requested_ids:
            placeholders = ",".join("?" for _ in requested_ids)
            where_sql += f" AND id IN ({placeholders})"
            params.extend(requested_ids)

        submissions = _dicts(
            db.execute(
                f"""SELECT id, member_id, title, email, status, cubby,
                           approval_status, reviewed_at, rejection_message, operator_note,
                           created_at, updated_at
                    FROM print_submissions
                    WHERE {where_sql}
                    ORDER BY created_at DESC
                    LIMIT ?""",
                (*params, _MAX_PRINTS),
            )
        )
        return {"prints": [_build_print_record(db, sub) for sub in submissions]}


def _public_queue_id(kind: str, raw_id: str) -> str:
    return hashlib.sha256(f"{kind}:{raw_id}".encode()).hexdigest()[:12]


@router.get("/queue")
def public_queue(request: Request, response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        printing_rows = _dicts(
            db.execute(
                """SELECT b.id,
                          b.title,
                          b.material,
                          b.color,
                          b.profile,
                          b.duration_s,
                          b.started_at,
                          p.name AS printer_name,
                          p.progress_pct AS progress_pct,
                          p.telemetry AS telemetry
                   FROM dispatch_batches b
                   LEFT JOIN printers p ON p.id = b.printer_id
                   WHERE b.state = 'printing'
                   ORDER BY b.started_at DESC, b.updated_at DESC"""
            )
        )
        printing = [
            {
                "id": _public_queue_id("batch", row["id"]),
                "title": row["title"],
                "printer": row.get("printer_name") or "Assigned printer",
                "material": row.get("material") or "PLA",
                "color": row.get("color") or "black",
                "profile_name": _PROFILE_LABELS.get(
                    row.get("profile") or "standard", row.get("profile") or "Standard"
                ),
                "progress": _printer_progress(row),
                "duration_s": row.get("duration_s"),
                "started_at": row.get("started_at"),
            }
            for row in printing_rows
        ]

        queued: list[dict[str, Any]] = []
        pending_batches = _dicts(
            db.execute(
                """SELECT b.id,
                          b.title,
                          b.material,
                          b.color,
                          b.profile,
                          b.duration_s,
                          b.state,
                          b.submitted_at,
                          p.name AS printer_name
                   FROM dispatch_batches b
                   LEFT JOIN printers p ON p.id = b.printer_id
                   WHERE b.state IN ('dispatch_pending', 'ready')
                   ORDER BY b.submitted_at ASC"""
            )
        )
        for row in pending_batches:
            queued.append(
                {
                    "id": _public_queue_id("batch", row["id"]),
                    "title": row["title"],
                    "printer": row.get("printer_name") or "Pending printer assignment",
                    "material": row.get("material") or "PLA",
                    "color": row.get("color") or "black",
                    "profile_name": _PROFILE_LABELS.get(
                        row.get("profile") or "standard",
                        row.get("profile") or "Standard",
                    ),
                    "est_duration_seconds": row.get("duration_s"),
                    "queue_state": row.get("state") or "ready",
                    "created_at": row.get("submitted_at"),
                }
            )

        sub_rows = _dicts(
            db.execute(
                """SELECT id, title, approval_status, created_at
                   FROM print_submissions s
                   WHERE s.status = 'submitted'
                     AND COALESCE(s.approval_status, 'pending') != 'rejected'
                     AND NOT EXISTS (
                         SELECT 1
                         FROM print_submission_parts p
                         JOIN dispatch_batch_items i ON i.part_id = p.id
                         JOIN dispatch_batches b ON b.id = i.batch_id
                         WHERE p.submission_id = s.id
                           AND b.state NOT IN ('failed', 'canceled')
                     )
                   ORDER BY s.priority DESC, s.created_at ASC
                   LIMIT ?""",
                (_MAX_PRINTS,),
            )
        )
        for sub in sub_rows:
            parts = _dicts(
                db.execute(
                    """SELECT id, profile, material, color, copies
                       FROM print_submission_parts
                       WHERE submission_id = ?
                       ORDER BY position ASC""",
                    (sub["id"],),
                )
            )
            part_ids = [p["id"] for p in parts]
            slices: list[dict[str, Any]] = []
            if part_ids:
                placeholders = ",".join("?" for _ in part_ids)
                slices = _dicts(
                    db.execute(
                        f"""SELECT part_id, status, duration_s, error, updated_at
                            FROM part_slices
                            WHERE part_id IN ({placeholders})
                            ORDER BY updated_at DESC""",
                        tuple(part_ids),
                    )
                )
            slice_status, _, est_duration_seconds = _derive_slice_summary(parts, slices)
            if slice_status == "failed":
                continue
            first_part = parts[0] if parts else None
            raw_profile = first_part["profile"] if first_part else "standard"
            total_copies = sum(int(p.get("copies") or 1) for p in parts)
            title = (
                sub["title"]
                if total_copies <= 1
                else f"{sub['title']} ×{total_copies}"
            )
            queued.append(
                {
                    "id": _public_queue_id("submission", sub["id"]),
                    "title": title,
                    "printer": "Pending printer assignment",
                    "material": first_part["material"] if first_part else "PLA",
                    "color": first_part["color"] if first_part else "black",
                    "profile_name": _PROFILE_LABELS.get(raw_profile, raw_profile),
                    "est_duration_seconds": est_duration_seconds,
                    "queue_state": (
                        "slicing" if slice_status == "processing" else "queued"
                    ),
                    "created_at": sub["created_at"],
                }
            )

        printer_rows = _dicts(
            db.execute(
                """SELECT p.id, p.name, p.model_key, p.manufacturer,
                          p.bed_x_mm, p.bed_y_mm, p.bed_z_mm,
                          COALESCE(
                              NULLIF(TRIM(p.loaded_material), ''),
                              (SELECT cb.material FROM dispatch_batches cb
                                WHERE cb.id = p.active_batch_id)
                          ) AS loaded_material,
                          COALESCE(
                              NULLIF(TRIM(p.loaded_color), ''),
                              (SELECT CASE
                                        WHEN LOWER(TRIM(cb.color)) = 'random' THEN NULL
                                        ELSE cb.color
                                      END
                                 FROM dispatch_batches cb
                                WHERE cb.id = p.active_batch_id)
                          ) AS loaded_color,
                          p.status
                   FROM printers p
                   WHERE EXISTS (
                       SELECT 1 FROM printer_connections pc
                       WHERE pc.printer_id = p.id
                         AND pc.enabled = 1
                   )
                   OR p.status = 'printing'
                   ORDER BY p.name ASC"""
            )
        )
        return {
            "printing": printing,
            "queued": queued,
            "printers": printer_rows,
        }


@router.get("/my-prints/{submission_id}/camera/snapshot")
def my_print_camera_snapshot(
    submission_id: str,
    request: Request,
    token: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
) -> Response:
    from .printer_gateway import fetch_printer_camera_snapshot
    from .printers import PrinterAuthError, PrinterConfigError, PrinterUnavailableError

    member = get_current_member(request, token)
    if member is None:
        raise HTTPException(401, "Sign in to view the printer camera.")

    try:
        normalized_id = str(UUID(submission_id))
    except ValueError as exc:
        raise HTTPException(404, "Print submission not found.") from exc

    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        sub = _dict_one(
            db.execute(
                "SELECT id, status, member_id, email FROM print_submissions WHERE id = ?",
                (normalized_id,),
            )
        )
        if sub is None:
            raise HTTPException(404, "Print submission not found.")

        if sub["member_id"] != member["id"] and not member.get("organizer"):
            _, member_emails = _member_identity(db, token)
            if sub["member_id"] is not None or (sub["email"] or "").strip().lower() not in member_emails:
                raise HTTPException(403, "You can only view cameras for your own prints.")

        batch = _dict_one(
            db.execute(
                """SELECT b.printer_id, b.state
                   FROM dispatch_batch_items i
                   JOIN dispatch_batches b ON b.id = i.batch_id
                   JOIN print_submission_parts p ON p.id = i.part_id
                   WHERE p.submission_id = ?
                     AND b.printer_id IS NOT NULL
                   ORDER BY CASE WHEN b.state = 'printing' THEN 0 ELSE 1 END,
                            b.updated_at DESC
                   LIMIT 1""",
                (normalized_id,),
            )
        )
        if not batch or not batch.get("printer_id") or (
            batch.get("state") != "printing" and sub.get("status") != "printing"
        ):
            return Response(status_code=204)
        printer_id = str(batch["printer_id"])

    try:
        frame = fetch_printer_camera_snapshot(printer_id, db_url, auth_token=auth_token)
    except PrinterConfigError as error:
        raise HTTPException(422, str(error)) from error
    except (PrinterAuthError, PrinterUnavailableError) as error:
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


@router.delete("/my-prints/{submission_id}")
def delete_my_print(
    submission_id: str,
    request: Request,
    token: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
    csrf_header: Annotated[str | None, Header(alias="X-CSRF-Token")] = None,
    csrf_cookie: Annotated[str | None, Cookie(alias=CSRF_COOKIE)] = None,
) -> dict[str, Any]:
    member = get_current_member(request, token)
    if member is None:
        raise HTTPException(401, "Sign in to delete a submitted print.")

    origin = request.headers.get("origin")
    allowed = getattr(request.app.state, "frontend_origins", ())
    if origin and allowed and origin not in allowed:
        raise HTTPException(403, "Untrusted request origin.")
    if (
        not csrf_header
        or not csrf_cookie
        or not hmac.compare_digest(csrf_header, csrf_cookie)
    ):
        raise HTTPException(403, "CSRF validation failed.")
    if not member.get("csrf_hash") or not hmac.compare_digest(
        _digest_hex(csrf_header), member["csrf_hash"]
    ):
        raise HTTPException(403, "CSRF validation failed.")

    try:
        normalized_id = str(UUID(submission_id))
    except ValueError as exc:
        raise HTTPException(404, "Print submission not found.") from exc

    db_url, auth_token = _database_config(request)
    now_iso = _utc_iso()
    with open_db(db_url, auth_token=auth_token) as db:
        _, member_emails = _member_identity(db, token)
        sub = _dict_one(
            db.execute(
                """SELECT id, member_id, email, title, status
                   FROM print_submissions
                   WHERE id = ?""",
                (normalized_id,),
            )
        )
        if sub is None:
            raise HTTPException(404, "Print submission not found.")

        email_matches = (
            sub["member_id"] is None
            and isinstance(sub["email"], str)
            and sub["email"].strip().lower() in member_emails
        )
        if sub["member_id"] != member["id"] and not email_matches:
            raise HTTPException(403, "You can only delete prints you submitted.")

        active_batch = db.execute(
            """SELECT 1
               FROM dispatch_batch_items i
               JOIN dispatch_batches b ON b.id = i.batch_id
               JOIN print_submission_parts p ON p.id = i.part_id
               WHERE p.submission_id = ?
                 AND b.state IN ('claimed', 'dispatch_pending', 'printing', 'awaiting_clearance')
               LIMIT 1""",
            (normalized_id,),
        ).fetchone()
        active_part = db.execute(
            """SELECT 1
               FROM print_submission_parts
               WHERE submission_id = ?
                 AND lifecycle_status IN ('printing', 'awaiting_clearance')
               LIMIT 1""",
            (normalized_id,),
        ).fetchone()
        if active_batch is not None or active_part is not None:
            raise HTTPException(
                409,
                "Cannot delete a print while it is printing or awaiting clearance. Ask an operator to cancel it first.",
            )

        ready_batch_ids = [
            row[0]
            for row in db.execute(
                """SELECT DISTINCT b.id
                   FROM dispatch_batches b
                   JOIN dispatch_batch_items i ON i.batch_id = b.id
                   JOIN print_submission_parts p ON p.id = i.part_id
                   WHERE p.submission_id = ? AND b.state = 'ready'""",
                (normalized_id,),
            ).fetchall()
        ]

        db.execute("DELETE FROM print_submissions WHERE id = ?", (normalized_id,))
        for batch_id in ready_batch_ids:
            db.execute(
                """DELETE FROM dispatch_batches
                   WHERE id = ?
                     AND state = 'ready'
                     AND NOT EXISTS (
                         SELECT 1 FROM dispatch_batch_items WHERE batch_id = ?
                     )""",
                (batch_id, batch_id),
            )

        db.execute(
            """INSERT INTO audit_events
                   (member_id, event_type, entity_type, entity_id, details, created_at)
               VALUES (?, 'submission_deleted', 'submission', ?, ?, ?)""",
            (
                member["id"],
                normalized_id,
                json.dumps({"title": sub["title"]}),
                now_iso,
            ),
        )

    return {"ok": True, "deleted": normalized_id}
