"""Read endpoint for student print lifecycle tracking on /my-prints."""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Cookie, Request, Response

from .db import open_db
from .operator_api import (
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
                           b.started_at AS started_at,
                           b.finished_at AS finished_at,
                           b.updated_at AS batch_updated_at,
                           i.outcome AS outcome,
                           i.cubby_code AS item_cubby,
                           p.name AS printer_name,
                           p.progress_pct AS progress_pct,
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

    raw_status = sub["status"]
    approval_status = sub.get("approval_status") or "pending"
    effective_status = raw_status
    if approval_status == "rejected":
        effective_status = "canceled"
    elif raw_status not in {"picked_up", "ready", "printing", "failed", "canceled"}:
        if any(b["batch_state"] == "printing" for b in batch_rows):
            effective_status = "printing"
        elif any(
            b["batch_state"] in {"awaiting_clearance", "cleared", "completed"}
            and b.get("outcome") == "success"
            and (b.get("item_cubby") or cubby)
            for b in batch_rows
        ):
            effective_status = "ready"
        elif raw_status == "submitted":
            if slice_status == "failed":
                effective_status = "failed"
            elif slice_status == "processing":
                effective_status = "slicing"
            elif slice_status == "ready":
                effective_status = "queued"

    printer_name = (
        latest_batch["printer_name"]
        if latest_batch and latest_batch.get("printer_name")
        else "Pending printer assignment"
    )
    if effective_status in {"ready", "picked_up"}:
        progress = 100
    elif effective_status == "printing":
        printing_batch = next(
            (b for b in batch_rows if b["batch_state"] == "printing"),
            latest_batch,
        )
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
        clauses: list[str] = []
        params: list[Any] = []
        if member_id:
            clauses.append("member_id = ?")
            params.append(member_id)
        if member_emails:
            placeholders = ",".join("?" for _ in member_emails)
            clauses.append(f"lower(trim(email)) IN ({placeholders})")
            params.extend(member_emails)
        if requested_ids:
            placeholders = ",".join("?" for _ in requested_ids)
            clauses.append(f"id IN ({placeholders})")
            params.extend(requested_ids)

        if not clauses:
            return {"prints": []}

        where_sql = " OR ".join(clauses)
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
