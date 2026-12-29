"""Operator print-queue screening and approval APIs."""

from __future__ import annotations

import json
import logging
import math
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import printer_gateway
from .copy_tracking import (
    PackableCopy,
    pack_single_plate,
    remaining_copy_indices,
    remaining_submission_copies,
)
from .db import open_db
from .email_service import enqueue_printing_notifications, flush_notification_outbox
from .operator_api import (
    _database_config,
    _dict_one,
    _dicts,
    _json_load,
    _sync_submission_status,
    _utc_iso,
    current_operator,
    mutation_operator,
)
from .operator_settings import _list_materials_with_colors, resolve_color_code
from .printers.base import PrinterError

router = APIRouter(prefix="/api", tags=["operator-approvals"])


class PartModification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    part_id: str = Field(..., min_length=1, max_length=128)
    rotation: list[float] | None = None
    mirror: bool | None = None
    scale_percent: float | None = Field(default=None, ge=0.01, le=10000)
    units: Literal["mm", "m", "in"] | None = None
    material: str | None = Field(default=None, min_length=1, max_length=64)
    color: str | None = Field(default=None, min_length=1, max_length=64)
    profile: Literal["draft", "standard", "high_strength"] | None = None
    supports: Literal["operator", "none", "tree", "normal"] | None = None
    support_angle: int | None = Field(default=None, ge=0, le=90)
    infill_percent: int | None = Field(default=None, ge=0, le=100)
    copies: int | None = Field(default=None, ge=1, le=100)

    @field_validator("material", "color")
    @classmethod
    def _strip_non_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Value cannot be blank.")
        return cleaned

    @field_validator("rotation")
    @classmethod
    def _validate_rotation(cls, value: list[float] | None) -> list[float] | None:
        if value is None:
            return None
        if len(value) != 9 or any(not math.isfinite(float(v)) for v in value):
            raise ValueError("rotation must be a finite 3x3 matrix (9 numbers).")
        return [float(v) for v in value]


class ApproveSubmissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operator_note: str | None = Field(default=None, max_length=2000)
    parts: list[PartModification] = Field(default_factory=list)


class RejectSubmissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(..., min_length=1, max_length=2000)

    @field_validator("message")
    @classmethod
    def _strip_message(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Rejection message cannot be blank.")
        return cleaned


class CancelQueuedSubmissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=2000)


class DispatchSubmissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    printer_id: str | None = Field(default=None, min_length=1, max_length=128)
    start_print: bool = True


def _select_best_printer(
    db,
    *,
    material: str,
    color: str,
    start_print: bool,
) -> dict[str, Any] | None:
    rows = _dicts(
        db.execute(
            """SELECT p.id, p.name, p.model_key, p.status, p.held, p.active_batch_id,
                      p.bed_x_mm, p.bed_y_mm, p.bed_z_mm, p.loaded_material, p.loaded_color,
                      COALESCE(c.enabled, 0) AS conn_enabled,
                      CASE
                          WHEN p.bed_clear = 0 AND EXISTS (
                              SELECT 1 FROM dispatch_batches cb
                              WHERE cb.printer_id = p.id
                                AND cb.state = 'canceled'
                                AND cb.finished_at IS NOT NULL
                                AND (p.bed_cleared_at IS NULL OR cb.finished_at >= p.bed_cleared_at)
                          ) THEN 1
                          ELSE 0
                      END AS has_uncleared_cancel
               FROM printers p
               LEFT JOIN printer_connections c ON c.printer_id = p.id"""
        )
    )
    req_mat = material.strip().lower()
    req_col = color.strip().lower()
    candidates: list[dict[str, Any]] = []
    for row in rows:
        if row["status"] in ("maintenance", "offline"):
            continue
        is_idle = (
            row["status"] == "available"
            and not bool(row["held"])
            and row["active_batch_id"] is None
            and not bool(row["has_uncleared_cancel"])
        )
        if start_print and not is_idle:
            continue
        candidates.append(row)
    if not candidates:
        return None

    def _rank(row: dict[str, Any]) -> tuple[int, int, int, int, str]:
        is_idle = (
            row["status"] == "available"
            and not bool(row["held"])
            and row["active_batch_id"] is None
            and not bool(row["has_uncleared_cancel"])
        )
        conn = bool(row.get("conn_enabled"))
        loaded_mat = str(row.get("loaded_material") or "").strip().lower()
        loaded_col = str(row.get("loaded_color") or "").strip().lower()
        mat_match = loaded_mat == req_mat
        col_match = mat_match and (req_col == "random" or loaded_col == req_col)
        return (
            0 if is_idle else 1,
            0 if conn else 1,
            0 if col_match else 1,
            0 if mat_match else 1,
            str(row["id"]),
        )

    candidates.sort(key=_rank)
    return candidates[0]


def _color_lookup(materials: list[dict[str, Any]]) -> dict[tuple[str, str], str]:
    lookup: dict[tuple[str, str], str] = {}
    for mat in materials:
        mat_name = str(mat["name"]).strip().lower()
        for col in mat.get("colors", []):
            col_name = str(col["name"]).strip().lower()
            lookup[(mat_name, col_name)] = str(col["code"])
    return lookup


def _load_parts_for_submissions(
    db,
    submission_ids: list[str],
    materials: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    if not submission_ids:
        return {}
    placeholders = ",".join("?" for _ in submission_ids)
    part_rows = _dicts(
        db.execute(
            f"""SELECT id,
                       submission_id,
                       position,
                       filename,
                       file_size_bytes,
                       file_sha256,
                       profile,
                       material,
                       color,
                       supports,
                       support_angle,
                       infill_percent,
                       units,
                       scale_percent,
                       copies,
                       mirror,
                       rotation,
                       bbox_x_mm,
                       bbox_y_mm,
                       bbox_z_mm,
                       lifecycle_status,
                       version
                FROM print_submission_parts
                WHERE submission_id IN ({placeholders})
                ORDER BY position ASC""",
            tuple(submission_ids),
        )
    )
    part_ids = [str(p["id"]) for p in part_rows]
    slices_by_part: dict[str, list[dict[str, Any]]] = {}
    if part_ids:
        part_placeholders = ",".join("?" for _ in part_ids)
        slice_rows = _dicts(
            db.execute(
                f"""SELECT part_id,
                           printer_model_key,
                           status,
                           duration_s,
                           filament_mm,
                           error,
                           updated_at
                    FROM part_slices
                    WHERE part_id IN ({part_placeholders})
                    ORDER BY updated_at DESC""",
                tuple(part_ids),
            )
        )
        for row in slice_rows:
            slices_by_part.setdefault(str(row["part_id"]), []).append(row)

    batches_by_part: dict[str, dict[str, Any]] = {}
    if part_ids:
        part_placeholders = ",".join("?" for _ in part_ids)
        batch_rows = _dicts(
            db.execute(
                f"""SELECT dbi.part_id,
                           b.id AS batch_id,
                           b.state AS batch_state,
                           b.printer_id,
                           pr.name AS printer_name,
                           b.started_at,
                           b.duration_s
                    FROM dispatch_batch_items dbi
                    JOIN dispatch_batches b ON b.id = dbi.batch_id
                    LEFT JOIN printers pr ON pr.id = b.printer_id
                    WHERE dbi.part_id IN ({part_placeholders})
                      AND b.state NOT IN ('canceled')
                    ORDER BY b.created_at DESC""",
                tuple(part_ids),
            )
        )
        for row in batch_rows:
            batches_by_part.setdefault(str(row["part_id"]), row)

    colors = _color_lookup(materials)
    by_submission: dict[str, list[dict[str, Any]]] = {}
    for row in part_rows:
        part_id = str(row["id"])
        sub_id = str(row["submission_id"])
        mat_key = str(row["material"]).strip().lower()
        col_key = str(row["color"]).strip().lower()
        color_code = colors.get((mat_key, col_key)) or resolve_color_code(str(row["color"]))
        rotation = _json_load(row["rotation"], [1, 0, 0, 0, 1, 0, 0, 0, 1])
        slices = slices_by_part.get(part_id, [])
        completed_slice = next((s for s in slices if s["status"] == "completed"), None)
        by_submission.setdefault(sub_id, []).append(
            {
                "id": part_id,
                "submission_id": sub_id,
                "position": row["position"],
                "filename": row["filename"],
                "file_size_bytes": row["file_size_bytes"],
                "file_sha256": row["file_sha256"],
                "profile": row["profile"],
                "material": row["material"],
                "color": row["color"],
                "color_code": color_code,
                "supports": row["supports"],
                "support_angle": row["support_angle"],
                "infill_percent": row["infill_percent"],
                "units": row["units"],
                "scale_percent": float(row["scale_percent"]),
                "copies": int(row["copies"]),
                "mirror": bool(row["mirror"]),
                "rotation": rotation,
                "bbox_x_mm": row["bbox_x_mm"],
                "bbox_y_mm": row["bbox_y_mm"],
                "bbox_z_mm": row["bbox_z_mm"],
                "lifecycle_status": row["lifecycle_status"],
                "version": row["version"],
                "model_url": f"/api/operator/approvals/{sub_id}/parts/{part_id}/model",
                "slice_summary": (
                    {
                        "printer_model_key": completed_slice["printer_model_key"],
                        "duration_s": completed_slice["duration_s"],
                        "filament_mm": completed_slice["filament_mm"],
                    }
                    if completed_slice
                    else None
                ),
                "slices": [
                    {
                        "printer_model_key": s["printer_model_key"],
                        "status": s["status"],
                        "duration_s": s["duration_s"],
                        "filament_mm": s["filament_mm"],
                        "error": s.get("error"),
                        "updated_at": s["updated_at"],
                    }
                    for s in slices
                ],
                "batch": batches_by_part.get(part_id),
            }
        )
    return by_submission


def _approval_counts(db) -> dict[str, int]:
    rows = _dicts(
        db.execute(
            """SELECT approval_status, count(*) AS total
               FROM print_submissions
               GROUP BY approval_status"""
        )
    )
    counts = {"pending": 0, "approved": 0, "rejected": 0}
    for row in rows:
        key = str(row["approval_status"])
        if key in counts:
            counts[key] = int(row["total"])
    return counts


def _fetch_submission_detail(db, submission_id: str) -> dict[str, Any] | None:
    sub = _dict_one(
        db.execute(
            """SELECT id,
                      title,
                      email,
                      notes,
                      status,
                      approval_status,
                      reviewed_by,
                      reviewed_at,
                      rejection_message,
                      operator_note,
                      created_at,
                      updated_at
               FROM print_submissions
               WHERE id = ?""",
            (submission_id,),
        )
    )
    if sub is None:
        return None
    materials = _list_materials_with_colors(db)
    parts_map = _load_parts_for_submissions(db, [submission_id], materials)
    sub["parts"] = parts_map.get(submission_id, [])
    return sub


def _queue_bucket(sub: dict[str, Any]) -> str:
    parts = sub.get("parts") or []
    if sub.get("status") == "printing" or any(
        p.get("lifecycle_status") == "printing" for p in parts
    ):
        return "printing"
    if (sub.get("approval_status") or "pending") == "pending":
        return "pending_approval"
    return "queued"


@router.get("/operator/queue")
def list_operator_queue(
    request: Request,
    _operator: Annotated[dict[str, Any], Depends(current_operator)],
    status: Literal["all", "printing", "queued", "pending_approval"] = Query(default="all"),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        materials = _list_materials_with_colors(db)
        submissions = _dicts(
            db.execute(
                """SELECT s.id, s.title, s.email, s.notes, s.status, s.priority,
                          COALESCE(s.approval_status, 'pending') AS approval_status,
                          s.reviewed_by, s.reviewed_at, s.rejection_message,
                          s.operator_note, s.created_at, s.updated_at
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
                     )
                   ORDER BY s.priority DESC, s.created_at ASC"""
            )
        )
        parts_map = _load_parts_for_submissions(
            db, [str(s["id"]) for s in submissions], materials
        )

    bucket_rank = {"printing": 0, "queued": 1, "pending_approval": 2}
    counts = {"all": 0, "printing": 0, "queued": 0, "pending_approval": 0}
    enriched: list[dict[str, Any]] = []
    for sub in submissions:
        sub_parts = parts_map.get(str(sub["id"]), [])
        sub["parts"] = sub_parts
        bucket = _queue_bucket(sub)
        sub["queue_state"] = bucket
        active_batch = next(
            (p["batch"] for p in sub_parts if p.get("batch")),
            None,
        )
        sub["assigned_printer_id"] = (
            active_batch.get("printer_id") if active_batch else None
        )
        sub["assigned_printer_name"] = (
            active_batch.get("printer_name") if active_batch else None
        )
        sub["batch_id"] = active_batch.get("batch_id") if active_batch else None
        sub["batch_state"] = active_batch.get("batch_state") if active_batch else None
        sub["started_at"] = active_batch.get("started_at") if active_batch else None
        counts["all"] += 1
        counts[bucket] += 1
        enriched.append(sub)

    enriched.sort(
        key=lambda s: (
            bucket_rank.get(s["queue_state"], 9),
            -float(s.get("priority") or 0.0),
            str(s.get("created_at") or ""),
        )
    )
    filtered = (
        enriched
        if status == "all"
        else [s for s in enriched if s["queue_state"] == status]
    )
    return {
        "items": filtered[offset : offset + limit],
        "counts": counts,
        "materials": materials,
        "server_time": _utc_iso(),
    }


@router.get("/operator/approvals")
def list_approvals(
    request: Request,
    _operator: Annotated[dict[str, Any], Depends(current_operator)],
    status: Literal["pending", "approved", "rejected", "all"] = Query(default="pending"),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:

    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        materials = _list_materials_with_colors(db)
        counts = _approval_counts(db)
        if status == "all":
            submissions = _dicts(
                db.execute(
                    """SELECT id, title, email, notes, status, approval_status,
                              reviewed_by, reviewed_at, rejection_message, operator_note,
                              created_at, updated_at
                       FROM print_submissions
                       ORDER BY (approval_status != 'pending'), created_at ASC
                       LIMIT ? OFFSET ?""",
                    (limit, offset),
                )
            )
        else:
            order = "created_at ASC" if status == "pending" else "reviewed_at DESC, created_at DESC"
            submissions = _dicts(
                db.execute(
                    f"""SELECT id, title, email, notes, status, approval_status,
                               reviewed_by, reviewed_at, rejection_message, operator_note,
                               created_at, updated_at
                        FROM print_submissions
                        WHERE approval_status = ?
                        ORDER BY {order}
                        LIMIT ? OFFSET ?""",
                    (status, limit, offset),
                )
            )
        parts_map = _load_parts_for_submissions(
            db, [str(s["id"]) for s in submissions], materials
        )
        for sub in submissions:
            sub["parts"] = parts_map.get(str(sub["id"]), [])
    return {
        "submissions": submissions,
        "counts": counts,
        "materials": materials,
        "server_time": _utc_iso(),
    }


@router.get("/operator/approvals/{submission_id}")
def get_approval_detail(
    submission_id: str,
    request: Request,
    _operator: Annotated[dict[str, Any], Depends(current_operator)],
) -> dict[str, Any]:

    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        sub = _fetch_submission_detail(db, submission_id)
        if sub is None:
            raise HTTPException(404, "Submission not found.")
        materials = _list_materials_with_colors(db)
    return {
        "submission": sub,
        "materials": materials,
        "server_time": _utc_iso(),
    }


@router.get("/operator/approvals/{submission_id}/parts/{part_id}/model")
def get_approval_part_model(
    submission_id: str,
    part_id: str,
    request: Request,
    _operator: Annotated[dict[str, Any], Depends(current_operator)],
) -> Response:

    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        row = _dict_one(
            db.execute(
                """SELECT filename, model
                   FROM print_submission_parts
                   WHERE id = ? AND submission_id = ?""",
                (part_id, submission_id),
            )
        )
    if row is None or row["model"] is None:
        raise HTTPException(404, "Part model not found.")
    safe_name = str(row["filename"]).replace('"', "").replace("\r", "").replace("\n", "")
    return Response(
        content=bytes(row["model"]),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'inline; filename="{safe_name}"',
            "Cache-Control": "private, max-age=300",
        },
    )


@router.post("/operator/approvals/{submission_id}/approve")
def approve_submission(
    submission_id: str,
    body: ApproveSubmissionRequest,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
    background_tasks: BackgroundTasks,
) -> dict[str, Any]:

    db_url, auth_token = _database_config(request)
    now_iso = _utc_iso()
    operator_note = body.operator_note.strip() if body.operator_note else None
    if operator_note == "":
        operator_note = None

    with open_db(db_url, auth_token=auth_token) as db:
        sub = _dict_one(
            db.execute(
                """SELECT id, title, email, status, approval_status
                   FROM print_submissions
                   WHERE id = ?""",
                (submission_id,),
            )
        )
        if sub is None:
            raise HTTPException(404, "Submission not found.")
        if sub["approval_status"] == "approved":
            raise HTTPException(409, "Submission is already approved.")

        existing_parts = {
            str(row["id"]): row
            for row in _dicts(
                db.execute(
                    """SELECT id, profile, material, color, supports, support_angle, infill_percent,
                              units, scale_percent, copies, mirror, rotation, lifecycle_status
                       FROM print_submission_parts
                       WHERE submission_id = ?""",
                    (submission_id,),
                )
            )
        }

        modified_parts: list[str] = []
        invalidated_slices = 0
        for mod in body.parts:
            existing = existing_parts.get(mod.part_id)
            if existing is None:
                raise HTTPException(404, f"Part '{mod.part_id}' not found in submission.")

            existing_rot = _json_load(existing["rotation"], [1, 0, 0, 0, 1, 0, 0, 0, 1])
            new_rot = mod.rotation if mod.rotation is not None else existing_rot
            new_mirror = mod.mirror if mod.mirror is not None else bool(existing["mirror"])
            new_scale = (
                mod.scale_percent
                if mod.scale_percent is not None
                else float(existing["scale_percent"])
            )
            new_units = mod.units if mod.units is not None else str(existing["units"])
            new_material = (
                mod.material.strip() if mod.material is not None else str(existing["material"])
            )
            new_color = mod.color.strip() if mod.color is not None else str(existing["color"])
            new_profile = mod.profile if mod.profile is not None else str(existing["profile"])
            new_supports = mod.supports if mod.supports is not None else str(existing["supports"])
            new_support_angle = (
                mod.support_angle
                if "support_angle" in mod.model_fields_set
                else existing["support_angle"]
            )
            new_infill_percent = (
                mod.infill_percent
                if "infill_percent" in mod.model_fields_set
                else existing["infill_percent"]
            )
            new_copies = mod.copies if mod.copies is not None else int(existing["copies"])

            slice_sensitive_changed = any(
                [
                    new_rot != existing_rot,
                    new_mirror != bool(existing["mirror"]),
                    abs(new_scale - float(existing["scale_percent"])) > 1e-6,
                    new_units != str(existing["units"]),
                    new_material != str(existing["material"]),
                    new_profile != str(existing["profile"]),
                    new_supports != str(existing["supports"]),
                    new_support_angle != existing["support_angle"],
                    new_infill_percent != existing["infill_percent"],
                ]
            )
            any_changed = (
                slice_sensitive_changed
                or new_color != str(existing["color"])
                or new_copies != int(existing["copies"])
            )

            if any_changed:
                modified_parts.append(mod.part_id)
                db.execute(
                    """UPDATE print_submission_parts
                       SET rotation = ?,
                           mirror = ?,
                           scale_percent = ?,
                           units = ?,
                           material = ?,
                           color = ?,
                           profile = ?,
                           supports = ?,
                           support_angle = ?,
                           infill_percent = ?,
                           copies = ?,
                           lifecycle_status = CASE
                               WHEN lifecycle_status = 'canceled' THEN 'submitted'
                               ELSE lifecycle_status
                           END,
                           version = version + 1,
                           updated_at = ?
                       WHERE id = ?""",
                    (
                        json.dumps(new_rot),
                        1 if new_mirror else 0,
                        new_scale,
                        new_units,
                        new_material,
                        new_color,
                        new_profile,
                        new_supports,
                        new_support_angle,
                        new_infill_percent,
                        new_copies,
                        now_iso,
                        mod.part_id,
                    ),
                )
                if slice_sensitive_changed:
                    cursor = db.execute(
                        "DELETE FROM part_slices WHERE part_id = ?",
                        (mod.part_id,),
                    )
                    invalidated_slices += int(cursor.rowcount or 0)

        # If submission was previously rejected/canceled, restore part lifecycle_status.
        if sub["status"] == "canceled":
            db.execute(
                """UPDATE print_submission_parts
                   SET lifecycle_status = 'submitted',
                       updated_at = ?
                   WHERE submission_id = ? AND lifecycle_status = 'canceled'""",
                (now_iso, submission_id),
            )

        db.execute(
            """UPDATE print_submissions
               SET approval_status = 'approved',
                   reviewed_by = ?,
                   reviewed_at = ?,
                   operator_note = ?,
                   rejection_message = NULL,
                   status = CASE WHEN status IN ('submitted', 'canceled') THEN 'slicing' ELSE status END,
                   updated_at = ?
               WHERE id = ?""",
            (
                operator["display_name"],
                now_iso,
                operator_note,
                now_iso,
                submission_id,
            ),
        )
        db.execute(
            """INSERT INTO audit_events (
                   member_id, event_type, entity_type, entity_id, details, created_at
               ) VALUES (?, 'submission_approved', 'submission', ?, ?, ?)""",
            (
                operator["id"],
                submission_id,
                json.dumps(
                    {
                        "reviewed_by": operator["display_name"],
                        "operator_note": operator_note,
                        "modified_parts": modified_parts,
                        "invalidated_slices": invalidated_slices,
                    }
                ),
                now_iso,
            ),
        )
        first_part_id = next(iter(existing_parts), None)
        db.execute(
            """INSERT INTO notification_outbox (
                   id, part_id, event_type, payload, created_at
               ) VALUES (?, ?, 'submission_approved', ?, ?)""",
            (
                str(uuid4()),
                first_part_id,
                json.dumps(
                    {
                        "submission_id": submission_id,
                        "recipient": sub["email"],
                        "title": sub["title"],
                        "operator_note": operator_note,
                    }
                ),
                now_iso,
            ),
        )
        db.commit()
        updated = _fetch_submission_detail(db, submission_id)

    background_tasks.add_task(flush_notification_outbox, db_url, auth_token)
    background_tasks.add_task(slice_and_schedule_submission, db_url, auth_token, submission_id)
    return {
        "submission": updated,
        "modified_parts": modified_parts,
        "invalidated_slices": invalidated_slices,
        "server_time": now_iso,
    }


def slice_and_schedule_submission(
    database_url: str,
    auth_token: str | None,
    submission_id: str,
) -> dict[str, Any]:
    """Slice all .stl parts of an approved submission for every makerspace printer model,
    then run zero-slice downtime-optimizing batching across idle printers."""
    from . import dispatch_worker
    from .batching.slicer import (
        MACHINE_PRESETS,
        SlicerUnavailableError,
        normalize_printer_name,
    )
    from .slice_worker import UnsupportedJob, slice_part_for_printer

    log = logging.getLogger(__name__)
    sliced_count = 0
    try:
        tasks: list[tuple[str, str]] = []
        with open_db(database_url, auth_token=auth_token) as db:
            model_rows = db.execute(
                """SELECT DISTINCT model_key
                   FROM printers
                   WHERE status NOT IN ('offline', 'maintenance')"""
            ).fetchall()
            model_keys: list[str] = []
            seen_models: set[str] = set()
            for (raw_key,) in model_rows:
                norm = normalize_printer_name(str(raw_key or ""))
                if norm in MACHINE_PRESETS and norm not in seen_models:
                    seen_models.add(norm)
                    model_keys.append(norm)

            part_rows = db.execute(
                "SELECT id, filename FROM print_submission_parts WHERE submission_id = ? ORDER BY position ASC",
                (submission_id,),
            ).fetchall()
            for part_id_raw, filename_raw in part_rows:
                if not str(filename_raw).lower().endswith(".stl"):
                    continue
                part_id = str(part_id_raw)
                for model_key in model_keys:
                    existing = db.execute(
                        """SELECT 1 FROM part_slices
                           WHERE part_id = ? AND printer_model_key = ?
                             AND status = 'completed' AND gcode IS NOT NULL""",
                        (part_id, model_key),
                    ).fetchone()
                    if existing is None:
                        tasks.append((part_id, model_key))

        for part_id, model_key in tasks:
            try:
                with open_db(database_url, auth_token=auth_token) as db:
                    slice_part_for_printer(db, part_id, model_key)
                sliced_count += 1
            except (
                UnsupportedJob,
                SlicerUnavailableError,
                ValueError,
                RuntimeError,
                OSError,
            ) as exc:
                log.warning(
                    "Auto-slice skipped for part %s on %s: %s",
                    part_id,
                    model_key,
                    exc,
                )
    finally:
        with open_db(database_url, auth_token=auth_token) as db:
            db.execute(
                """UPDATE print_submissions
                   SET status = 'submitted', updated_at = ?
                   WHERE id = ? AND status = 'slicing'""",
                (_utc_iso(), submission_id),
            )
            db.commit()

    dispatched: list[dict[str, Any]] = []
    try:
        dispatched = dispatch_worker.schedule_and_dispatch_printers(
            database_url, auth_token=auth_token, start_print=True, force=False
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Auto-schedule after approval failed for %s: %s", submission_id, exc)
    return {"sliced": sliced_count, "dispatched": dispatched}


@router.post("/operator/queue/schedule")
def trigger_auto_schedule(
    request: Request,
    _operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    """Force zero-slice batching & dispatch across idle printers regardless of pending approvals."""
    from . import dispatch_worker

    db_url, auth_token = _database_config(request)
    dispatched = dispatch_worker.schedule_and_dispatch_printers(
        db_url, auth_token=auth_token, start_print=True, force=True
    )
    return {"dispatched": dispatched, "server_time": _utc_iso()}


@router.post("/operator/queue/{submission_id}/cancel")
def cancel_queued_submission(
    submission_id: str,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
    body: CancelQueuedSubmissionRequest | None = None,
) -> dict[str, Any]:
    """Cancel a queued or pending submission before it starts printing."""
    db_url, auth_token = _database_config(request)
    now_iso = _utc_iso()
    reason = body.reason.strip() if (body and body.reason and body.reason.strip()) else None

    with open_db(db_url, auth_token=auth_token) as db:
        sub = _dict_one(
            db.execute(
                "SELECT id, title, status, approval_status FROM print_submissions WHERE id = ?",
                (submission_id,),
            )
        )
        if sub is None:
            raise HTTPException(404, "Submission not found.")
        if sub["status"] in ("canceled", "picked_up"):
            raise HTTPException(
                409, f"Submission cannot be canceled in status '{sub['status']}'."
            )
        active_hw_batch = db.execute(
            """SELECT b.id
               FROM dispatch_batches b
               JOIN dispatch_batch_items dbi ON dbi.batch_id = b.id
               JOIN print_submission_parts p ON p.id = dbi.part_id
               WHERE p.submission_id = ?
                 AND b.state IN ('printing', 'dispatch_pending', 'awaiting_clearance')
               LIMIT 1""",
            (submission_id,),
        ).fetchone()
        if active_hw_batch is not None:
            raise HTTPException(
                409,
                "Submission is currently printing or awaiting clearance; cancel it from the active printer instead.",
            )

        ready_batch_ids = [
            str(row[0])
            for row in db.execute(
                """SELECT DISTINCT b.id
                   FROM dispatch_batches b
                   JOIN dispatch_batch_items dbi ON dbi.batch_id = b.id
                   JOIN print_submission_parts p ON p.id = dbi.part_id
                   WHERE p.submission_id = ? AND b.state = 'ready'""",
                (submission_id,),
            ).fetchall()
        ]
        other_affected: list[dict[str, Any]] = []
        if ready_batch_ids:
            placeholders = ",".join("?" for _ in ready_batch_ids)
            other_affected = _dicts(
                db.execute(
                    f"""SELECT DISTINCT p.id AS part_id, p.submission_id
                        FROM dispatch_batch_items dbi
                        JOIN print_submission_parts p ON p.id = dbi.part_id
                        WHERE dbi.batch_id IN ({placeholders})
                          AND p.submission_id != ?""",
                    (*ready_batch_ids, submission_id),
                )
            )
        for ready_batch_id in ready_batch_ids:
            db.execute(
                """UPDATE dispatch_batches
                   SET state = 'canceled', version = version + 1, updated_at = ?
                   WHERE id = ? AND state = 'ready'""",
                (now_iso, ready_batch_id),
            )
        if other_affected:
            other_part_ids = [str(r["part_id"]) for r in other_affected]
            part_placeholders = ",".join("?" for _ in other_part_ids)
            db.execute(
                f"""UPDATE print_submission_parts
                    SET lifecycle_status = CASE
                            WHEN retry_count > 0 THEN 'requeued'
                            ELSE 'submitted'
                        END,
                        version = version + 1,
                        updated_at = ?
                    WHERE id IN ({part_placeholders})
                      AND lifecycle_status = 'queued'
                      AND NOT EXISTS (
                          SELECT 1
                          FROM dispatch_batch_items dbi
                          JOIN dispatch_batches db2 ON db2.id = dbi.batch_id
                          WHERE dbi.part_id = print_submission_parts.id
                            AND db2.state IN ('ready', 'dispatch_pending', 'printing', 'awaiting_clearance')
                      )""",
                (now_iso, *other_part_ids),
            )
            for other_sub_id in sorted({str(r["submission_id"]) for r in other_affected}):
                _sync_submission_status(db, other_sub_id, now_iso)

        db.execute(
            """UPDATE print_submission_parts
               SET lifecycle_status = 'canceled', version = version + 1, updated_at = ?
               WHERE submission_id = ?
                 AND lifecycle_status NOT IN ('ready_for_pickup', 'picked_up', 'canceled')""",
            (now_iso, submission_id),
        )
        db.execute(
            """UPDATE print_submissions
               SET status = 'canceled', updated_at = ?
               WHERE id = ?""",
            (now_iso, submission_id),
        )
        db.execute(
            """INSERT INTO audit_events (
                   member_id, event_type, entity_type, entity_id, details, created_at
               ) VALUES (?, 'submission_canceled', 'submission', ?, ?, ?)""",
            (
                operator["id"],
                submission_id,
                json.dumps(
                    {
                        "canceled_by": operator["display_name"],
                        "reason": reason,
                    }
                ),
                now_iso,
            ),
        )
        db.commit()

    return {
        "submission_id": submission_id,
        "status": "canceled",
        "server_time": now_iso,
    }


@router.post("/operator/approvals/{submission_id}/reject")
def reject_submission(
    submission_id: str,
    body: RejectSubmissionRequest,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
    background_tasks: BackgroundTasks,
) -> dict[str, Any]:

    db_url, auth_token = _database_config(request)
    now_iso = _utc_iso()

    with open_db(db_url, auth_token=auth_token) as db:
        sub = _dict_one(
            db.execute(
                """SELECT id, title, email, approval_status
                   FROM print_submissions
                   WHERE id = ?""",
                (submission_id,),
            )
        )
        if sub is None:
            raise HTTPException(404, "Submission not found.")
        if sub["approval_status"] == "approved":
            raise HTTPException(409, "Approved submissions cannot be rejected here.")

        db.execute(
            """UPDATE print_submissions
               SET approval_status = 'rejected',
                   reviewed_by = ?,
                   reviewed_at = ?,
                   rejection_message = ?,
                   status = 'canceled',
                   updated_at = ?
               WHERE id = ?""",
            (
                operator["display_name"],
                now_iso,
                body.message,
                now_iso,
                submission_id,
            ),
        )
        db.execute(
            """UPDATE print_submission_parts
               SET lifecycle_status = 'canceled',
                   version = version + 1,
                   updated_at = ?
               WHERE submission_id = ?""",
            (now_iso, submission_id),
        )
        db.execute(
            """INSERT INTO audit_events (
                   member_id, event_type, entity_type, entity_id, details, created_at
               ) VALUES (?, 'submission_rejected', 'submission', ?, ?, ?)""",
            (
                operator["id"],
                submission_id,
                json.dumps(
                    {
                        "reviewed_by": operator["display_name"],
                        "message": body.message,
                    }
                ),
                now_iso,
            ),
        )
        first_part_row = _dict_one(
            db.execute(
                "SELECT id FROM print_submission_parts WHERE submission_id = ? ORDER BY position LIMIT 1",
                (submission_id,),
            )
        )
        db.execute(
            """INSERT INTO notification_outbox (
                   id, part_id, event_type, payload, created_at
               ) VALUES (?, ?, 'submission_rejected', ?, ?)""",
            (
                str(uuid4()),
                first_part_row["id"] if first_part_row else None,
                json.dumps(
                    {
                        "submission_id": submission_id,
                        "recipient": sub["email"],
                        "title": sub["title"],
                        "message": body.message,
                    }
                ),
                now_iso,
            ),
        )
        db.commit()
        updated = _fetch_submission_detail(db, submission_id)

    background_tasks.add_task(flush_notification_outbox, db_url, auth_token)
    return {
        "submission": updated,
        "server_time": now_iso,
    }


@router.post("/operator/approvals/{submission_id}/dispatch")
def dispatch_approved_submission(
    submission_id: str,
    body: DispatchSubmissionRequest,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
    background_tasks: BackgroundTasks,
) -> dict[str, Any]:
    from .slice_worker import UnsupportedJob, slice_part_for_printer

    db_url, auth_token = _database_config(request)
    now_iso = _utc_iso()

    with open_db(db_url, auth_token=auth_token) as db:
        sub = _dict_one(
            db.execute(
                """SELECT id, title, email, status, approval_status, priority, created_at
                   FROM print_submissions
                   WHERE id = ?""",
                (submission_id,),
            )
        )
        if sub is None:
            raise HTTPException(404, "Submission not found.")
        if sub["approval_status"] != "approved":
            raise HTTPException(409, "Submission must be approved before dispatching to a printer.")
        if sub["status"] in ("ready", "picked_up", "canceled"):
            raise HTTPException(
                409, f"Submission cannot be dispatched in status '{sub['status']}'."
            )

        parts = _dicts(
            db.execute(
                """SELECT id, filename, material, color, profile, copies
                   FROM print_submission_parts
                   WHERE submission_id = ?
                   ORDER BY position ASC""",
                (submission_id,),
            )
        )
        if not parts:
            raise HTTPException(400, "Submission has no parts to print.")
        if len(parts) > 1:
            raise HTTPException(
                400,
                "Direct single-printer dispatch only supports single-part submissions; "
                "multi-part submissions are dispatched per part by the queue worker.",
            )
        part = parts[0]

        if body.printer_id is not None:
            printer = _dict_one(
                db.execute(
                    """SELECT id, name, model_key, status, held, active_batch_id, bed_x_mm, bed_y_mm
                       FROM printers
                       WHERE id = ?""",
                    (body.printer_id,),
                )
            )
            if printer is None:
                raise HTTPException(404, "Target printer not found.")
            if body.start_print:
                if printer["status"] != "available" or printer["held"] or printer["active_batch_id"]:
                    raise HTTPException(409, "Target printer is unavailable for dispatch.")
            elif printer["status"] in ("maintenance", "offline"):
                raise HTTPException(409, "Target printer is offline or in maintenance.")
            selected_printer_id = str(printer["id"])
            assign_printer = True
        else:
            printer = _select_best_printer(
                db,
                material=str(part["material"]),
                color=str(part["color"]),
                start_print=body.start_print,
            )
            if printer is None:
                raise HTTPException(409, "No compatible printers are available.")
            selected_printer_id = str(printer["id"])
            assign_printer = body.start_print

        part_id = str(part["id"])
        copies = int(part.get("copies") or 1)
        rem_copies = remaining_copy_indices(db, part_id, copies)
        if copies == 1:
            if sub["status"] in ("queued", "printing"):
                raise HTTPException(
                    409, f"Submission cannot be dispatched in status '{sub['status']}'."
                )
            if not rem_copies:
                raise HTTPException(409, "Submission already has an active dispatch batch.")
        elif not rem_copies:
            if sub["status"] in ("queued", "printing"):
                raise HTTPException(
                    409, f"Submission cannot be dispatched in status '{sub['status']}'."
                )
            raise HTTPException(409, "Submission already has an active dispatch batch.")

        model_key = str(printer["model_key"])
        slice_row = _dict_one(
            db.execute(
                """SELECT id, gcode, duration_s, filament_mm
                   FROM part_slices
                   WHERE part_id = ? AND printer_model_key = ? AND status = 'completed'
                         AND gcode IS NOT NULL""",
                (part_id, model_key),
            )
        )

        # Atomically claim the submission so a concurrent dispatch (API or
        # queue worker) cannot slice and upload the same submission twice.
        claimed_sub = db.execute(
            """UPDATE print_submissions
               SET status = 'queued', updated_at = ?
               WHERE id = ? AND status = ? AND approval_status = 'approved'""",
            (now_iso, submission_id, sub["status"]),
        )
        if claimed_sub.rowcount != 1:
            raise HTTPException(409, "Submission was claimed by a concurrent dispatch.")
        db.commit()

    def _restore_submission_claim() -> None:
        with open_db(db_url, auth_token=auth_token) as db:
            restore_status = str(sub["status"])
            if restore_status == "slicing":
                completed = db.execute(
                    """SELECT 1 FROM part_slices
                       WHERE part_id = ? AND status = 'completed' AND gcode IS NOT NULL
                       LIMIT 1""",
                    (part_id,),
                ).fetchone()
                if completed is not None:
                    restore_status = "submitted"
            db.execute(
                """UPDATE print_submissions
                   SET status = ?, updated_at = ?
                   WHERE id = ? AND status = 'queued'""",
                (restore_status, _utc_iso(), submission_id),
            )
            db.commit()

    # Atomically claim the part as well so the queue worker cannot pick it up
    # while this dispatch is slicing and uploading. 'requeued' parts are
    # re-dispatchable.
    with open_db(db_url, auth_token=auth_token) as db:
        prev_row = db.execute(
            "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?",
            (part_id,),
        ).fetchone()
        prev_part_lifecycle = str(prev_row[0]) if prev_row else "submitted"
        claimed_part = db.execute(
            """UPDATE print_submission_parts
               SET lifecycle_status = 'queued', version = version + 1, updated_at = ?
               WHERE id = ? AND lifecycle_status IN ('submitted', 'requeued', 'printing')""",
            (now_iso, part_id),
        )
        part_claimed = claimed_part.rowcount == 1
        if part_claimed:
            db.commit()
    if not part_claimed:
        _restore_submission_claim()
        raise HTTPException(409, "Part is not in a dispatchable state.")

    def _restore_part_claim() -> None:
        with open_db(db_url, auth_token=auth_token) as db:
            db.execute(
                """UPDATE print_submission_parts
                   SET lifecycle_status = ?, version = version + 1, updated_at = ?
                   WHERE id = ? AND lifecycle_status = 'queued'""",
                (prev_part_lifecycle, _utc_iso(), part_id),
            )
            db.commit()

    if slice_row is not None and slice_row["gcode"] is not None:
        slice_id: str | None = str(slice_row["id"])
        gcode_bytes = bytes(slice_row["gcode"])
        duration_s = float(slice_row["duration_s"] or 0.0)
        filament_mm = float(slice_row["filament_mm"] or 0.0)
    else:
        # Keep the slicing connection's transaction contained: on failure the
        # `with` block rolls back and closes before the restore helpers open
        # their own connections (avoids nested write locks).
        try:
            with open_db(db_url, auth_token=auth_token) as db:
                sliced = slice_part_for_printer(db, part_id, model_key)
                gcode_bytes = bytes(sliced["gcode"])
                duration_s = float(sliced["duration_s"])
                filament_mm = float(sliced["filament_mm"])
                latest_slice = _dict_one(
                    db.execute(
                        "SELECT id FROM part_slices WHERE part_id = ? AND printer_model_key = ?",
                        (part_id, model_key),
                    )
                )
                slice_id = str(latest_slice["id"]) if latest_slice else None
        except UnsupportedJob as exc:
            _restore_part_claim()
            _restore_submission_claim()
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Slicing failed for submission %s part %s: %s",
                submission_id,
                part_id,
                exc,
            )
            _restore_part_claim()
            _restore_submission_claim()
            raise HTTPException(
                502, "Slicing failed. Check the model geometry and try again."
            ) from exc

    packable = [
        PackableCopy(
            submission_id=submission_id,
            part_id=part_id,
            copy_index=copy_idx,
            slice_id=slice_id or "",
            filename=str(part["filename"]),
            title=str(sub["title"]),
            material=str(part["material"]),
            color=str(part["color"]),
            profile=str(part["profile"]),
            gcode_bytes=gcode_bytes,
            duration_s=duration_s,
            filament_mm=filament_mm,
            created_at=str(sub["created_at"]),
        )
        for copy_idx in rem_copies
    ]
    try:
        packed = pack_single_plate(
            packable,
            model_key,
            bed_x_mm=printer["bed_x_mm"],
            bed_y_mm=printer["bed_y_mm"],
        )
    except ValueError as exc:
        _restore_part_claim()
        _restore_submission_claim()
        raise HTTPException(400, str(exc)) from exc
    gcode_bytes = packed.gcode_bytes
    duration_s = packed.duration_s
    filament_mm = packed.filament_mm

    stem = "".join(
        ch if (ch.isalnum() or ch in ("-", "_")) else "_"
        for ch in Path(str(part["filename"])).stem
    ).strip("_") or "print"
    gcode_filename = f"{stem}_{submission_id[:8]}.gcode"

    batch_id = str(uuid4())
    initial_priority = float(sub.get("priority") or 0.0)
    needs_upload = body.start_print or (
        assign_printer
        and printer["status"] == "available"
        and not printer["held"]
        and not printer["active_batch_id"]
    )
    printer_claimed = True
    if needs_upload:
        with open_db(db_url, auth_token=auth_token) as db:
            claimed = db.execute(
                """UPDATE printers
                   SET status = 'dispatch_pending', active_batch_id = ?, updated_at = ?
                   WHERE id = ? AND status = 'available' AND held = 0 AND active_batch_id IS NULL""",
                (batch_id, now_iso, selected_printer_id),
            )
            printer_claimed = claimed.rowcount == 1
            if printer_claimed:
                db.commit()
    if not printer_claimed:
        _restore_part_claim()
        _restore_submission_claim()
        raise HTTPException(409, "Target printer is unavailable for dispatch.")

    def _release_printer_claim() -> None:
        if not needs_upload:
            return
        with open_db(db_url, auth_token=auth_token) as db:
            db.execute(
                """UPDATE printers
                   SET status = 'available', active_batch_id = NULL, updated_at = ?
                   WHERE id = ? AND active_batch_id = ?""",
                (_utc_iso(), selected_printer_id, batch_id),
            )
            db.commit()

    def _fail_pending_batch(reason: str) -> None:
        with open_db(db_url, auth_token=auth_token) as db:
            db.execute(
                """UPDATE dispatch_batches
                   SET state = 'failed', failure_reason = ?, updated_at = ?
                   WHERE id = ? AND state = 'dispatch_pending'""",
                (reason, _utc_iso(), batch_id),
            )
            db.commit()

    # Insert the batch in 'dispatch_pending' (or 'ready' if not uploading) BEFORE
    # calling upload_gcode so printers.active_batch_id never references a phantom row.
    initial_batch_state = "dispatch_pending" if needs_upload else "ready"
    with open_db(db_url, auth_token=auth_token) as db:
        db.execute(
            """INSERT INTO dispatch_batches (
                   id, printer_id, printer_model_key, title, material, color, profile,
                   state, initial_priority, duration_s, merged_gcode, merged_gcode_sha256,
                   submitted_at, started_at, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)""",
            (
                batch_id,
                selected_printer_id if assign_printer else None,
                model_key,
                sub["title"],
                part["material"],
                part["color"],
                part["profile"],
                initial_batch_state,
                initial_priority,
                duration_s,
                gcode_bytes,
                sha256(gcode_bytes).hexdigest(),
                sub["created_at"],
                now_iso,
                now_iso,
            ),
        )
        for placed in packed.items:
            db.execute(
                """INSERT INTO dispatch_batch_items (
                       batch_id, part_id, copy_index, part_slice_id,
                       placement_x_mm, placement_y_mm, width_mm, height_mm, rotated_90
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    batch_id,
                    part_id,
                    placed.item.copy_index,
                    slice_id,
                    placed.x_mm,
                    placed.y_mm,
                    float(placed.width_mm),
                    float(placed.height_mm),
                    1 if placed.rotated_90 else 0,
                ),
            )
        db.commit()

    if not needs_upload:
        remote_path: str | None = None
        started = False
    else:
        try:
            adapter = printer_gateway.get_adapter_for_printer(
                selected_printer_id, db_url, auth_token=auth_token
            )
        except PrinterError as exc:
            logging.getLogger(__name__).warning(
                "Adapter init failed for printer %s: %s", selected_printer_id, exc
            )
            _fail_pending_batch(f"adapter_error: {type(exc).__name__}")
            _release_printer_claim()
            _restore_part_claim()
            _restore_submission_claim()
            raise HTTPException(
                400, "Printer connection is not properly configured."
            ) from exc
        except Exception:
            _fail_pending_batch("adapter_error")
            _release_printer_claim()
            _restore_part_claim()
            _restore_submission_claim()
            raise

        try:
            upload_res = adapter.upload_gcode(
                gcode_filename, gcode_bytes, start_print=body.start_print
            )
            remote_path = upload_res.remote_path
            started = upload_res.started
        except PrinterError as exc:
            logging.getLogger(__name__).warning(
                "Printer upload failed for printer %s batch %s: %s",
                selected_printer_id,
                batch_id,
                exc,
            )
            _fail_pending_batch(f"upload_error: {type(exc).__name__}")
            _release_printer_claim()
            _restore_part_claim()
            _restore_submission_claim()
            raise HTTPException(
                502, "Printer upload failed. Check the printer connection and try again."
            ) from exc
        except Exception:
            _fail_pending_batch("upload_error")
            _release_printer_claim()
            _restore_part_claim()
            _restore_submission_claim()
            raise
        finally:
            close_fn = getattr(adapter, "close", None)
            if callable(close_fn):
                close_fn()

    batch_state = "printing" if body.start_print else "ready"
    part_status = "printing" if body.start_print else "queued"
    expected_batch_state = "dispatch_pending" if needs_upload else "ready"
    with open_db(db_url, auth_token=auth_token) as db:
        updated_batch = db.execute(
            """UPDATE dispatch_batches
               SET state = ?,
                   started_at = ?,
                   updated_at = ?
               WHERE id = ? AND state = ?""",
            (
                batch_state,
                now_iso if body.start_print else None,
                now_iso,
                batch_id,
                expected_batch_state,
            ),
        )
        if updated_batch.rowcount != 1:
            raise HTTPException(409, "Dispatch batch was modified concurrently.")
        if needs_upload:
            if body.start_print:
                db.execute(
                    """UPDATE printers
                       SET status = 'printing', updated_at = ?
                       WHERE id = ? AND active_batch_id = ?""",
                    (now_iso, selected_printer_id, batch_id),
                )
            else:
                db.execute(
                    """UPDATE printers
                       SET status = 'available', active_batch_id = NULL, updated_at = ?
                       WHERE id = ? AND active_batch_id = ?""",
                    (now_iso, selected_printer_id, batch_id),
                )
        rem_after = remaining_submission_copies(db, submission_id)
        effective_sub_status = "printing" if (body.start_print and rem_after == 0) else "queued"
        db.execute(
            """UPDATE print_submissions
               SET status = ?, updated_at = ?
               WHERE id = ?""",
            (effective_sub_status, now_iso, submission_id),
        )
        db.execute(
            """UPDATE print_submission_parts
               SET lifecycle_status = ?, version = version + 1, updated_at = ?
               WHERE id = ?""",
            (part_status, now_iso, part_id),
        )
        db.execute(
            """INSERT INTO audit_events (
                   member_id, event_type, entity_type, entity_id, details, created_at
               ) VALUES (?, 'submission_dispatched', 'submission', ?, ?, ?)""",
            (
                operator["id"],
                submission_id,
                json.dumps(
                    {
                        "reviewed_by": operator["display_name"],
                        "printer_id": selected_printer_id if assign_printer else None,
                        "printer_model_key": model_key,
                        "batch_id": batch_id,
                        "remote_path": remote_path,
                        "started": started,
                    }
                ),
                now_iso,
            ),
        )
        if body.start_print:
            printer_gateway.sync_printer_loaded_filament(
                db,
                selected_printer_id,
                part["material"],
                part["color"],
                now_iso,
            )
            enqueue_printing_notifications(
                db,
                batch_id,
                now_iso,
                printer_name=str(printer["name"]),
            )
        db.commit()

    if body.start_print:
        background_tasks.add_task(flush_notification_outbox, db_url, auth_token)

    if assign_printer:
        try:
            printer_gateway.refresh_printer(selected_printer_id, db_url, auth_token=auth_token)
        except PrinterError as exc:
            logging.getLogger(__name__).warning("Post-dispatch refresh skipped: %s", exc)

    return {
        "batch_id": batch_id,
        "printer_id": selected_printer_id if assign_printer else None,
        "printer_name": printer["name"] if assign_printer else None,
        "printer_model_key": model_key,
        "remote_path": remote_path,
        "started": started,
        "duration_s": duration_s,
        "filament_mm": filament_mm,
        "server_time": now_iso,
    }
