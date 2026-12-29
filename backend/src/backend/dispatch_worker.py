"""Automatic queue dispatch and live telemetry polling worker."""

from __future__ import annotations

import argparse
import json
import logging
import math
import signal
import threading
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

from dotenv import load_dotenv

from . import printer_gateway
from .copy_tracking import (
    PackableCopy,
    PackedPlateResult,
    pack_single_plate,
    remaining_copy_indices,
    remaining_submission_copies,
)
from .db import get_database_config, open_db
from .email_service import enqueue_printing_notifications, flush_notification_outbox
from .operator_api import _dict_one, _dicts, _utc_iso
from .printers.base import PrinterError
from .priority_scheduling import StaffShift, remaining_staffed_seconds

LOG = logging.getLogger(__name__)


def _parse_shift_ts(raw: str) -> datetime:
    ts = datetime.fromisoformat(str(raw))
    if ts.tzinfo is None or ts.utcoffset() is None:
        ts = ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)


def _remaining_staffed_limit(db: Any, now: datetime) -> float | None:
    """Return remaining continuous staffed seconds, or None when no shifts exist."""
    rows = db.execute("SELECT starts_at, ends_at FROM staff_shifts").fetchall()
    if not rows:
        return None
    shifts: list[StaffShift] = []
    for starts_at, ends_at in rows:
        try:
            shifts.append(StaffShift(_parse_shift_ts(starts_at), _parse_shift_ts(ends_at)))
        except (ValueError, TypeError) as exc:
            LOG.warning("Ignoring invalid staff_shifts row (%r, %r): %s", starts_at, ends_at, exc)
    return remaining_staffed_seconds(shifts, now)


def _fits_staff_shift(duration_s: float | None, remaining_s: float | None) -> bool:
    """FR-10 shift-fit gate: when shifts are configured, require 0 < duration_s < remaining."""
    if remaining_s is None:
        return True
    if duration_s is None or not math.isfinite(duration_s) or duration_s <= 0:
        return False
    return duration_s < remaining_s


def _load_gcodes_for_slices(
    database_url: str,
    auth_token: str | None,
    slice_ids: list[str],
    cache: dict[str, bytes],
) -> None:
    missing = [sid for sid in dict.fromkeys(slice_ids) if sid not in cache]
    if not missing:
        return
    placeholders = ",".join("?" for _ in missing)
    with open_db(database_url, auth_token=auth_token) as db:
        rows = db.execute(
            f"SELECT id, gcode FROM part_slices WHERE id IN ({placeholders}) AND gcode IS NOT NULL",
            tuple(missing),
        ).fetchall()
    for slice_id, gcode in rows:
        cache[str(slice_id)] = bytes(gcode)


def _optimistic_bucket_score(
    bucket: list[dict[str, Any]],
    *,
    loaded_mat: str,
    loaded_col: str,
) -> tuple[float, int, int, str]:
    max_prio = max(float(item["priority"]) for item in bucket)
    plate_mat = str(bucket[0]["material"]).strip().lower()
    bucket_cols = {str(item["color"]).strip().lower() for item in bucket}
    mat_match = loaded_mat != "" and loaded_mat == plate_mat
    col_match = mat_match and (loaded_col in bucket_cols or "random" in bucket_cols)
    min_penalty = 0 if col_match else (1 if mat_match else 2)
    min_created = min(str(item["created_at"]) for item in bucket)
    return (-max_prio, min_penalty, -len(bucket), min_created)


def _trim_bucket_to_shift(
    bucket: list[PackableCopy],
    remaining_shift_s: float,
) -> list[PackableCopy]:
    trimmed: list[PackableCopy] = []
    acc = 0.0
    for item in bucket:
        dur = float(item.duration_s or 0.0)
        if dur <= 0 or not math.isfinite(dur):
            continue
        if acc + dur < remaining_shift_s:
            trimmed.append(item)
            acc += dur
    return trimmed


def dispatch_next_for_printer(
    database_url: str,
    printer_id: str,
    *,
    auth_token: str | None = None,
    start_print: bool = True,
) -> dict[str, Any] | None:
    """Dispatch the oldest approved, sliced submission to an idle connected printer."""
    now_dt = datetime.now(UTC)
    now_iso = _utc_iso()
    ready_batch: dict[str, Any] | None = None
    ready_items: list[dict[str, Any]] = []
    ready_entries: list[dict[str, Any]] = []
    needs_slice_entries: list[dict[str, Any]] = []

    with open_db(database_url, auth_token=auth_token) as db:
        printer = _dict_one(
            db.execute(
                """SELECT p.id, p.name, p.model_key, p.status, p.held, p.active_batch_id,
                          p.bed_x_mm, p.bed_y_mm, p.bed_z_mm,
                          p.loaded_material, p.loaded_color,
                          p.bed_clear, p.bed_cleared_at
                   FROM printers p
                   JOIN printer_connections c ON c.printer_id = p.id
                   WHERE p.id = ? AND c.enabled = 1
                     AND (
                         p.bed_clear = 1
                         OR NOT EXISTS (
                             SELECT 1 FROM dispatch_batches cb
                             WHERE cb.printer_id = p.id
                               AND cb.state = 'canceled'
                               AND cb.finished_at IS NOT NULL
                               AND (p.bed_cleared_at IS NULL OR cb.finished_at >= p.bed_cleared_at)
                         )
                     )""",
                (printer_id,),
            )
        )
        if printer is None:
            return None
        if (
            printer["status"] != "available"
            or bool(printer["held"])
            or printer["active_batch_id"] is not None
        ):
            return None

        remaining_shift_s = _remaining_staffed_limit(db, now_dt)
        if remaining_shift_s is not None and remaining_shift_s <= 0.0:
            return None

        if start_print:
            ready_candidates = _dicts(
                db.execute(
                    """SELECT b.id, b.printer_id, b.printer_model_key, b.title,
                              b.material, b.color, b.duration_s
                       FROM dispatch_batches b
                       WHERE b.state = 'ready'
                         AND b.merged_gcode IS NOT NULL
                         AND (b.printer_id = ? OR (b.printer_id IS NULL AND b.printer_model_key = ?))
                         AND NOT EXISTS (
                             SELECT 1
                             FROM dispatch_batch_items dbi
                             JOIN print_submission_parts p ON p.id = dbi.part_id
                             JOIN print_submissions s ON s.id = p.submission_id
                             WHERE dbi.batch_id = b.id
                               AND s.approval_status != 'approved'
                         )
                       ORDER BY b.initial_priority DESC, b.submitted_at ASC, b.id ASC""",
                    (printer_id, printer["model_key"]),
                )
            )
            for cand in ready_candidates:
                dur = None if cand.get("duration_s") is None else float(cand["duration_s"])
                if not _fits_staff_shift(dur, remaining_shift_s):
                    continue
                gcode_row = db.execute(
                    "SELECT merged_gcode FROM dispatch_batches WHERE id = ? AND merged_gcode IS NOT NULL",
                    (cand["id"],),
                ).fetchone()
                if gcode_row is None:
                    continue
                cand["merged_gcode"] = bytes(gcode_row[0])
                ready_batch = cand
                ready_items = _dicts(
                    db.execute(
                        """SELECT dbi.part_id, p.submission_id
                           FROM dispatch_batch_items dbi
                           JOIN print_submission_parts p ON p.id = dbi.part_id
                           WHERE dbi.batch_id = ?""",
                        (ready_batch["id"],),
                    )
                )
                break

        if ready_batch is None:
            rows = _dicts(
                db.execute(
                    """SELECT s.id AS submission_id,
                              s.title,
                              s.created_at,
                              s.priority,
                              p.id AS part_id,
                              p.filename,
                              p.material,
                              p.color,
                              p.profile,
                              p.copies,
                              p.lifecycle_status,
                              ps.id AS slice_id,
                              ps.status AS slice_status,
                              CASE WHEN ps.gcode IS NOT NULL THEN 1 ELSE 0 END AS has_gcode,
                              ps.duration_s,
                              ps.filament_mm,
                              ps.footprint_min_x,
                              ps.footprint_min_y,
                              ps.footprint_max_x,
                              ps.footprint_max_y
                       FROM print_submissions s
                       JOIN print_submission_parts p ON p.submission_id = s.id
                       LEFT JOIN part_slices ps ON ps.part_id = p.id AND ps.printer_model_key = ?
                       WHERE s.approval_status = 'approved'
                         AND s.status IN ('submitted', 'slicing', 'queued', 'printing')
                         AND p.lifecycle_status IN ('submitted', 'requeued', 'printing')
                       ORDER BY s.priority DESC, s.created_at ASC, p.position ASC""",
                    (printer["model_key"],),
                )
            )
            for row in rows:
                copies = int(row.get("copies") or 1)
                if row["lifecycle_status"] == "printing" and copies <= 1:
                    continue
                rem_copies = remaining_copy_indices(db, str(row["part_id"]), copies)
                if not rem_copies:
                    continue
                row["rem_copies"] = rem_copies
                if row.get("slice_status") == "completed" and bool(row.get("has_gcode")):
                    ready_entries.append(row)
                elif str(row["filename"]).lower().endswith(".stl"):
                    needs_slice_entries.append(row)

    if ready_batch is not None:
        ready_batch_id = str(ready_batch["id"])
        orig_batch_printer_id = ready_batch["printer_id"]
        with open_db(database_url, auth_token=auth_token) as db:
            claimed_printer = db.execute(
                """UPDATE printers
                   SET status = 'dispatch_pending', active_batch_id = ?, updated_at = ?
                   WHERE id = ? AND status = 'available' AND held = 0 AND active_batch_id IS NULL
                     AND (
                         bed_clear = 1
                         OR NOT EXISTS (
                             SELECT 1 FROM dispatch_batches cb
                             WHERE cb.printer_id = printers.id
                               AND cb.state = 'canceled'
                               AND cb.finished_at IS NOT NULL
                               AND (printers.bed_cleared_at IS NULL OR cb.finished_at >= printers.bed_cleared_at)
                         )
                     )""",
                (ready_batch_id, now_iso, printer_id),
            )
            if claimed_printer.rowcount != 1:
                return None
            claimed_batch = db.execute(
                """UPDATE dispatch_batches
                   SET state = 'dispatch_pending', printer_id = ?, updated_at = ?
                   WHERE id = ? AND state = 'ready'""",
                (printer_id, now_iso, ready_batch_id),
            )
            if claimed_batch.rowcount != 1:
                db.rollback()
                return None

        def _rollback_ready_claim() -> None:
            rollback_iso = _utc_iso()
            with open_db(database_url, auth_token=auth_token) as db:
                db.execute(
                    """UPDATE dispatch_batches
                       SET state = 'ready', printer_id = ?, started_at = NULL, updated_at = ?
                       WHERE id = ? AND state = 'dispatch_pending'""",
                    (orig_batch_printer_id, rollback_iso, ready_batch_id),
                )
                db.execute(
                    """UPDATE printers
                       SET status = 'available', active_batch_id = NULL, updated_at = ?
                       WHERE id = ? AND active_batch_id = ?""",
                    (rollback_iso, printer_id, ready_batch_id),
                )

        try:
            adapter = printer_gateway.get_adapter_for_printer(
                printer_id, database_url, auth_token=auth_token
            )
        except Exception:
            _rollback_ready_claim()
            raise

        try:
            upload_res = adapter.upload_gcode(
                f"batch_{ready_batch_id[:8]}.gcode",
                bytes(ready_batch["merged_gcode"]),
                start_print=True,
            )
        except Exception:
            _rollback_ready_claim()
            raise
        finally:
            close_fn = getattr(adapter, "close", None)
            if callable(close_fn):
                close_fn()

        distinct_pids = list(dict.fromkeys(str(r["part_id"]) for r in ready_items))
        distinct_sids = list(dict.fromkeys(str(r["submission_id"]) for r in ready_items))
        done_iso = _utc_iso()
        with open_db(database_url, auth_token=auth_token) as db:
            updated_batch = db.execute(
                """UPDATE dispatch_batches
                   SET state = 'printing', started_at = ?, updated_at = ?
                   WHERE id = ? AND state = 'dispatch_pending'""",
                (done_iso, done_iso, ready_batch_id),
            )
            if updated_batch.rowcount != 1:
                return None
            db.execute(
                """UPDATE printers
                   SET status = 'printing', updated_at = ?
                   WHERE id = ? AND active_batch_id = ?""",
                (done_iso, printer_id, ready_batch_id),
            )
            for pid in distinct_pids:
                db.execute(
                    """UPDATE print_submission_parts
                       SET lifecycle_status = 'printing', version = version + 1, updated_at = ?
                       WHERE id = ? AND lifecycle_status IN ('queued', 'submitted', 'requeued')""",
                    (done_iso, pid),
                )
            for sid in distinct_sids:
                rem = remaining_submission_copies(db, sid)
                sub_status = "printing" if rem == 0 else "queued"
                db.execute(
                    "UPDATE print_submissions SET status = ?, updated_at = ? WHERE id = ?",
                    (sub_status, done_iso, sid),
                )
            printer_gateway.sync_printer_loaded_filament(
                db,
                printer_id,
                str(ready_batch["material"]),
                str(ready_batch["color"]),
                done_iso,
            )
            enqueue_printing_notifications(
                db,
                ready_batch_id,
                done_iso,
                printer_name=str(printer["name"]),
            )

        return {
            "batch_id": ready_batch_id,
            "submission_id": distinct_sids[0] if distinct_sids else None,
            "title": ready_batch["title"],
            "printer_id": printer_id,
            "remote_path": upload_res.remote_path,
            "started": upload_res.started,
            "item_count": len(ready_items),
        }

    # On-demand slicing runs outside the candidate-scan DB connection so the DB
    # is never held locked across OrcaSlicer invocations.
    if needs_slice_entries:
        from .batching.slicer import SlicerUnavailableError
        from .slice_worker import UnsupportedJob, slice_part_for_printer

        for row in needs_slice_entries:
            try:
                with open_db(database_url, auth_token=auth_token) as slice_db:
                    slice_part_for_printer(
                        slice_db, str(row["part_id"]), str(printer["model_key"])
                    )
            except (UnsupportedJob, SlicerUnavailableError, ValueError, RuntimeError, OSError) as exc:
                LOG.warning(
                    "On-demand slicing skipped for part %s on %s: %s",
                    row["part_id"],
                    printer["model_key"],
                    exc,
                )
                continue

            with open_db(database_url, auth_token=auth_token) as db:
                refreshed = _dict_one(
                    db.execute(
                        """SELECT id AS slice_id, duration_s, filament_mm,
                                  footprint_min_x, footprint_min_y,
                                  footprint_max_x, footprint_max_y
                           FROM part_slices
                           WHERE part_id = ? AND printer_model_key = ?
                             AND status = 'completed' AND gcode IS NOT NULL""",
                        (row["part_id"], printer["model_key"]),
                    )
                )
            if refreshed is None:
                continue
            row.update(refreshed)
            ready_entries.append(row)

    # Expand metadata-only copy entries (without loading G-code BLOBs yet).
    meta_items: list[dict[str, Any]] = []
    for row in ready_entries:
        dur = None if row.get("duration_s") is None else float(row["duration_s"])
        if not _fits_staff_shift(dur, remaining_shift_s):
            continue
        for copy_idx in row["rem_copies"]:
            meta_items.append(
                {
                    "submission_id": str(row["submission_id"]),
                    "part_id": str(row["part_id"]),
                    "copy_index": int(copy_idx),
                    "slice_id": str(row["slice_id"]),
                    "filename": str(row["filename"]),
                    "title": str(row["title"]),
                    "material": str(row["material"]),
                    "color": str(row["color"]),
                    "profile": str(row["profile"]),
                    "duration_s": float(dur or 0.0),
                    "filament_mm": float(row.get("filament_mm") or 0.0),
                    "created_at": str(row["created_at"]),
                    "priority": float(row.get("priority") or 0.0),
                }
            )
    if not meta_items:
        return None

    # Zero-slice downtime optimization: group cached items by (material, profile, color)
    # and score candidate plates using metadata first, loading G-code BLOBs only for
    # buckets that can beat the best plate found so far.
    by_mp: dict[tuple[str, str], dict[str, list[dict[str, Any]]]] = {}
    for item in meta_items:
        mp = (item["material"].strip().lower(), item["profile"].strip().lower())
        col = item["color"].strip().lower()
        by_mp.setdefault(mp, {}).setdefault(col, []).append(item)

    candidate_buckets: list[list[dict[str, Any]]] = []
    for color_map in by_mp.values():
        random_items = color_map.get("random", [])
        concrete_colors = [c for c in color_map if c != "random"]
        if concrete_colors:
            for col in concrete_colors:
                candidate_buckets.append(color_map[col] + random_items)
        elif random_items:
            candidate_buckets.append(random_items)

    loaded_mat = str(printer.get("loaded_material") or "").strip().lower()
    loaded_col = str(printer.get("loaded_color") or "").strip().lower()

    scored_buckets = sorted(
        (
            (_optimistic_bucket_score(b, loaded_mat=loaded_mat, loaded_col=loaded_col), b)
            for b in candidate_buckets
        ),
        key=lambda pair: pair[0],
    )

    gcode_cache: dict[str, bytes] = {}
    best_packed: PackedPlateResult | None = None
    best_score: tuple[float, int, int, str] | None = None

    for optimistic_score, meta_bucket in scored_buckets:
        if best_score is not None and optimistic_score >= best_score:
            continue
        _load_gcodes_for_slices(
            database_url,
            auth_token,
            [str(item["slice_id"]) for item in meta_bucket],
            gcode_cache,
        )
        remaining_bucket: list[PackableCopy] = []
        for item in meta_bucket:
            raw_gcode = gcode_cache.get(str(item["slice_id"]))
            if raw_gcode is None:
                continue
            remaining_bucket.append(
                PackableCopy(
                    submission_id=item["submission_id"],
                    part_id=item["part_id"],
                    copy_index=item["copy_index"],
                    slice_id=item["slice_id"],
                    filename=item["filename"],
                    title=item["title"],
                    material=item["material"],
                    color=item["color"],
                    profile=item["profile"],
                    gcode_bytes=raw_gcode,
                    duration_s=item["duration_s"],
                    filament_mm=item["filament_mm"],
                    created_at=item["created_at"],
                    priority=item["priority"],
                )
            )

        while remaining_bucket:
            try:
                packed_cand = pack_single_plate(
                    remaining_bucket,
                    str(printer["model_key"]),
                    bed_x_mm=printer["bed_x_mm"],
                    bed_y_mm=printer["bed_y_mm"],
                )
            except ValueError as exc:
                LOG.warning(
                    "Skipping oversized anchor %s for printer %s: %s",
                    remaining_bucket[0].part_id,
                    printer_id,
                    exc,
                )
                remaining_bucket = remaining_bucket[1:]
                continue

            if remaining_shift_s is not None and not _fits_staff_shift(
                packed_cand.duration_s, remaining_shift_s
            ):
                if len(packed_cand.items) > 1:
                    trimmed = _trim_bucket_to_shift(remaining_bucket, remaining_shift_s)
                    if trimmed:
                        try:
                            packed_cand = pack_single_plate(
                                trimmed,
                                str(printer["model_key"]),
                                bed_x_mm=printer["bed_x_mm"],
                                bed_y_mm=printer["bed_y_mm"],
                            )
                        except ValueError as exc:
                            bad_item = trimmed[0]
                            LOG.warning(
                                "Skipping oversized anchor %s for printer %s: %s",
                                bad_item.part_id,
                                printer_id,
                                exc,
                            )
                            remaining_bucket = [
                                item for item in remaining_bucket if item is not bad_item
                            ]
                            continue
                if not _fits_staff_shift(packed_cand.duration_s, remaining_shift_s):
                    break

            max_prio = max(p.item.priority for p in packed_cand.items)
            plate_mat = packed_cand.items[0].item.material.strip().lower()
            plate_cols = {p.item.color.strip().lower() for p in packed_cand.items}
            mat_match = loaded_mat != "" and loaded_mat == plate_mat
            col_match = mat_match and (loaded_col in plate_cols or plate_cols == {"random"})
            filament_penalty = 0 if col_match else (1 if mat_match else 2)
            min_created = min(p.item.created_at for p in packed_cand.items)
            score = (-max_prio, filament_penalty, -len(packed_cand.items), min_created)
            if best_score is None or score < best_score:
                best_score = score
                best_packed = packed_cand
            break

    if best_packed is None:
        return None

    packed = best_packed
    anchor = packed.items[0].item
    distinct_part_ids = list(dict.fromkeys(p.item.part_id for p in packed.items))
    distinct_submission_ids = list(dict.fromkeys(p.item.submission_id for p in packed.items))
    initial_priority = max(p.item.priority for p in packed.items)

    batch_color = anchor.color
    if batch_color.strip().lower() == "random":
        for placed in packed.items:
            if placed.item.color.strip().lower() != "random":
                batch_color = placed.item.color
                break
    batch_title = anchor.title
    if len(distinct_submission_ids) > 1:
        batch_title = f"{anchor.title} (+{len(distinct_submission_ids) - 1} more)"

    batch_id = str(uuid4())
    gcode_bytes = packed.gcode_bytes
    gcode_sha = sha256(gcode_bytes).hexdigest()

    part_needed_copies: dict[str, set[int]] = {}
    for placed in packed.items:
        part_needed_copies.setdefault(placed.item.part_id, set()).add(placed.item.copy_index)

    # Phase 1: atomically claim printer, re-verify remaining copies, create the
    # dispatch_pending batch + items, and reserve part lifecycles before upload.
    prev_lifecycles: dict[str, str] = {}
    with open_db(database_url, auth_token=auth_token) as db:
        db.execute(
            """INSERT INTO dispatch_batches (
                   id, printer_id, printer_model_key, title, material, color, profile,
                   state, initial_priority, duration_s, merged_gcode, merged_gcode_sha256,
                   submitted_at, started_at, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, 'dispatch_pending', ?, ?, ?, ?, ?, NULL, ?, ?)""",
            (
                batch_id,
                printer_id,
                printer["model_key"],
                batch_title,
                anchor.material,
                batch_color,
                anchor.profile,
                float(initial_priority),
                float(packed.duration_s),
                gcode_bytes,
                gcode_sha,
                anchor.created_at,
                now_iso,
                now_iso,
            ),
        )
        if start_print:
            claimed = db.execute(
                """UPDATE printers
                   SET status = 'dispatch_pending', active_batch_id = ?, updated_at = ?
                   WHERE id = ? AND status = 'available' AND held = 0 AND active_batch_id IS NULL
                     AND (
                         bed_clear = 1
                         OR NOT EXISTS (
                             SELECT 1 FROM dispatch_batches cb
                             WHERE cb.printer_id = printers.id
                               AND cb.state = 'canceled'
                               AND cb.finished_at IS NOT NULL
                               AND (printers.bed_cleared_at IS NULL OR cb.finished_at >= printers.bed_cleared_at)
                         )
                     )""",
                (batch_id, now_iso, printer_id),
            )
            if claimed.rowcount != 1:
                db.rollback()
                return None

        for pid in distinct_part_ids:
            part_row = db.execute(
                "SELECT copies, lifecycle_status FROM print_submission_parts WHERE id = ?",
                (pid,),
            ).fetchone()
            if part_row is None:
                db.rollback()
                return None
            copies_val = int(part_row[0] or 1)
            prev_status = str(part_row[1])
            if prev_status not in ("submitted", "requeued", "printing"):
                db.rollback()
                return None
            still_remaining = set(remaining_copy_indices(db, pid, copies_val))
            if not part_needed_copies[pid].issubset(still_remaining):
                db.rollback()
                return None
            prev_lifecycles[pid] = prev_status
            if prev_status in ("submitted", "requeued"):
                claimed_part = db.execute(
                    """UPDATE print_submission_parts
                       SET lifecycle_status = 'queued', version = version + 1, updated_at = ?
                       WHERE id = ? AND lifecycle_status = ?""",
                    (now_iso, pid, prev_status),
                )
                if claimed_part.rowcount != 1:
                    db.rollback()
                    return None

        for placed in packed.items:
            db.execute(
                """INSERT INTO dispatch_batch_items (
                       batch_id, part_id, copy_index, part_slice_id,
                       placement_x_mm, placement_y_mm, width_mm, height_mm, rotated_90
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    batch_id,
                    placed.item.part_id,
                    placed.item.copy_index,
                    placed.item.slice_id,
                    placed.x_mm,
                    placed.y_mm,
                    float(placed.width_mm),
                    float(placed.height_mm),
                    1 if placed.rotated_90 else 0,
                ),
            )

    def _rollback_new_batch_claim(reason: str) -> None:
        rollback_iso = _utc_iso()
        with open_db(database_url, auth_token=auth_token) as db:
            db.execute(
                """UPDATE dispatch_batches
                   SET state = 'failed', failure_reason = ?, finished_at = ?, updated_at = ?
                   WHERE id = ? AND state = 'dispatch_pending'""",
                (reason[:500], rollback_iso, rollback_iso, batch_id),
            )
            if start_print:
                db.execute(
                    """UPDATE printers
                       SET status = 'available', active_batch_id = NULL, updated_at = ?
                       WHERE id = ? AND active_batch_id = ?""",
                    (rollback_iso, printer_id, batch_id),
                )
            for pid, prev_status in prev_lifecycles.items():
                if prev_status in ("submitted", "requeued"):
                    db.execute(
                        """UPDATE print_submission_parts
                           SET lifecycle_status = ?, version = version + 1, updated_at = ?
                           WHERE id = ? AND lifecycle_status = 'queued'""",
                        (prev_status, rollback_iso, pid),
                    )

    try:
        adapter = printer_gateway.get_adapter_for_printer(
            printer_id, database_url, auth_token=auth_token
        )
    except Exception as exc:
        _rollback_new_batch_claim(f"Adapter error: {exc}")
        raise

    stem = "".join(
        ch if (ch.isalnum() or ch in ("-", "_")) else "_"
        for ch in Path(anchor.filename).stem
    ).strip("_") or "print"
    submission_id = anchor.submission_id
    if len(packed.items) == 1:
        gcode_filename = f"{stem}_{anchor.part_id[:8]}.gcode"
    else:
        gcode_filename = f"batch_{batch_id[:8]}.gcode"

    try:
        upload_res = adapter.upload_gcode(
            gcode_filename, gcode_bytes, start_print=start_print
        )
    except Exception as exc:
        _rollback_new_batch_claim(f"Upload failed: {exc}")
        raise
    finally:
        close_fn = getattr(adapter, "close", None)
        if callable(close_fn):
            close_fn()

    # Phase 2: transition dispatch_pending -> printing (or ready) after upload succeeds.
    batch_state = "printing" if start_print else "ready"
    part_status = "printing" if start_print else "queued"
    done_iso = _utc_iso()

    with open_db(database_url, auth_token=auth_token) as db:
        updated_batch = db.execute(
            """UPDATE dispatch_batches
               SET state = ?, started_at = ?, updated_at = ?
               WHERE id = ? AND state = 'dispatch_pending'""",
            (batch_state, done_iso if start_print else None, done_iso, batch_id),
        )
        if updated_batch.rowcount != 1:
            return None
        if start_print:
            db.execute(
                """UPDATE printers
                   SET status = 'printing', updated_at = ?
                   WHERE id = ? AND active_batch_id = ?""",
                (done_iso, printer_id, batch_id),
            )
        for pid in distinct_part_ids:
            db.execute(
                """UPDATE print_submission_parts
                   SET lifecycle_status = ?, version = version + 1, updated_at = ?
                   WHERE id = ? AND lifecycle_status IN ('queued', 'submitted', 'requeued')""",
                (part_status, done_iso, pid),
            )
        for sid in distinct_submission_ids:
            rem_copies = remaining_submission_copies(db, sid)
            sub_status = "printing" if (start_print and rem_copies == 0) else "queued"
            db.execute(
                "UPDATE print_submissions SET status = ?, updated_at = ? WHERE id = ?",
                (sub_status, done_iso, sid),
            )
        if start_print:
            printer_gateway.sync_printer_loaded_filament(
                db,
                printer_id,
                anchor.material,
                batch_color,
                done_iso,
            )
        for sid in distinct_submission_ids:
            db.execute(
                """INSERT INTO audit_events (
                       member_id, event_type, entity_type, entity_id, details, created_at
                   ) VALUES (NULL, 'submission_dispatched', 'submission', ?, ?, ?)""",
                (
                    sid,
                    json.dumps(
                        {
                            "worker": "dispatch_worker",
                            "printer_id": printer_id,
                            "batch_id": batch_id,
                            "remote_path": upload_res.remote_path,
                            "started": upload_res.started,
                            "item_count": len(packed.items),
                            "merged": packed.merged,
                        }
                    ),
                    done_iso,
                ),
            )
        if start_print:
            enqueue_printing_notifications(
                db,
                batch_id,
                done_iso,
                printer_name=str(printer["name"]),
            )

    LOG.info(
        "Dispatched %r (%d item(s), merged=%s) to %s -> %s (started=%s)",
        batch_title,
        len(packed.items),
        packed.merged,
        printer_id,
        upload_res.remote_path,
        upload_res.started,
    )
    return {
        "batch_id": batch_id,
        "submission_id": submission_id,
        "title": batch_title,
        "printer_id": printer_id,
        "remote_path": upload_res.remote_path,
        "started": upload_res.started,
        "item_count": len(packed.items),
    }


def tick_once(
    database_url: str,
    *,
    auth_token: str | None = None,
    start_print: bool = True,
) -> list[dict[str, Any]]:
    """Refresh telemetry for all enabled connected printers and dispatch ready prints."""
    with open_db(database_url, auth_token=auth_token) as db:
        conns = _dicts(
            db.execute(
                "SELECT printer_id FROM printer_connections WHERE enabled = 1 ORDER BY printer_id"
            )
        )

    dispatched: list[dict[str, Any]] = []
    for row in conns:
        printer_id = str(row["printer_id"])
        try:
            telemetry = printer_gateway.refresh_printer(printer_id, database_url, auth_token=auth_token)
            if telemetry is None:
                continue
        except PrinterError as exc:
            LOG.warning("Telemetry refresh failed for %s: %s", printer_id, exc)
            continue

        try:
            job = dispatch_next_for_printer(
                database_url,
                printer_id,
                auth_token=auth_token,
                start_print=start_print,
            )
            if job is not None:
                dispatched.append(job)
        except PrinterError as exc:
            LOG.warning("Dispatch failed for %s: %s", printer_id, exc)
    try:
        flush_notification_outbox(database_url, auth_token=auth_token)
    except Exception as exc:  # noqa: BLE001
        LOG.warning("Notification outbox flush failed: %s", exc)
    return dispatched


def schedule_and_dispatch_printers(
    database_url: str,
    *,
    auth_token: str | None = None,
    start_print: bool = True,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Run zero-slice batching & dispatch across all currently idle connected printers.

    Unless ``force=True``, waits until there are no ``pending`` approvals so
    back-to-back approvals can be batched together once screening finishes.
    """
    with open_db(database_url, auth_token=auth_token) as db:
        if not force:
            pending_count = db.execute(
                "SELECT count(*) FROM print_submissions WHERE approval_status = 'pending'"
            ).fetchone()[0]
            slicing_count = db.execute(
                "SELECT count(*) FROM print_submissions WHERE approval_status = 'approved' AND status = 'slicing'"
            ).fetchone()[0]
            if int(pending_count or 0) > 0 or int(slicing_count or 0) > 0:
                return []
        idle = _dicts(
            db.execute(
                """SELECT p.id
                   FROM printers p
                   JOIN printer_connections c ON c.printer_id = p.id
                   WHERE c.enabled = 1
                     AND p.status = 'available'
                     AND p.held = 0
                     AND p.active_batch_id IS NULL
                   ORDER BY p.id"""
            )
        )
    dispatched: list[dict[str, Any]] = []
    for row in idle:
        pid = str(row["id"])
        try:
            job = dispatch_next_for_printer(
                database_url,
                pid,
                auth_token=auth_token,
                start_print=start_print,
            )
            if job is not None:
                dispatched.append(job)
        except PrinterError as exc:
            LOG.warning("Auto-dispatch failed for %s: %s", pid, exc)
    if dispatched:
        try:
            flush_notification_outbox(database_url, auth_token=auth_token)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("Notification outbox flush failed: %s", exc)
    return dispatched


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="PrintHive live dispatch & telemetry worker")
    parser.add_argument("--poll-seconds", type=float, default=5.0)
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--upload-only",
        action="store_true",
        help="Upload G-code without starting the print automatically",
    )
    args = parser.parse_args(argv)
    if not math.isfinite(args.poll_seconds) or args.poll_seconds <= 0:
        parser.error("--poll-seconds must be positive and finite")

    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    database_url, auth_token = get_database_config()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")

    stop_event = threading.Event()
    prev_handlers: dict[int, Any] = {}

    def _handle_stop(signum: int, _frame: Any) -> None:
        LOG.info("Received signal %s; shutting down dispatch worker cleanly", signum)
        stop_event.set()

    if not args.once:
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                prev_handlers[sig] = signal.signal(sig, _handle_stop)
            except (ValueError, OSError):
                pass

    backoff = 0.0
    max_backoff = max(60.0, args.poll_seconds)
    try:
        while not stop_event.is_set():
            try:
                tick_once(database_url, auth_token=auth_token, start_print=not args.upload_only)
                backoff = 0.0
            except Exception:
                LOG.exception("Dispatch worker tick failed")
                if args.once:
                    raise
                backoff = (
                    min(max_backoff, max(args.poll_seconds, backoff * 2.0))
                    if backoff > 0
                    else args.poll_seconds
                )
                stop_event.wait(backoff)
                continue
            if args.once:
                return
            stop_event.wait(args.poll_seconds)
    finally:
        for sig, handler in prev_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass


if __name__ == "__main__":
    main()
