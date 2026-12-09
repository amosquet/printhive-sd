"""Automatic queue dispatch and live telemetry polling worker."""

from __future__ import annotations

import argparse
import json
import logging
import math
import time
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

from dotenv import load_dotenv

from . import printer_gateway
from .copy_tracking import (
    PackableCopy,
    pack_single_plate,
    remaining_copy_indices,
    remaining_submission_copies,
)
from .db import get_database_config, open_db
from .email_service import enqueue_printing_notifications, flush_notification_outbox
from .operator_api import _dict_one, _dicts, _utc_iso
from .printers.base import PrinterError

LOG = logging.getLogger(__name__)


def dispatch_next_for_printer(
    database_url: str,
    printer_id: str,
    *,
    auth_token: str | None = None,
    start_print: bool = True,
) -> dict[str, Any] | None:
    """Dispatch the oldest approved, sliced submission to an idle connected printer."""
    now_iso = _utc_iso()
    with open_db(database_url, auth_token=auth_token) as db:
        printer = _dict_one(
            db.execute(
                """SELECT p.id, p.name, p.model_key, p.status, p.held, p.active_batch_id,
                          p.bed_x_mm, p.bed_y_mm, p.bed_z_mm,
                          p.loaded_material, p.loaded_color
                   FROM printers p
                   JOIN printer_connections c ON c.printer_id = p.id
                   WHERE p.id = ? AND c.enabled = 1""",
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

        ready_batch = (
            _dict_one(
                db.execute(
                    """SELECT b.id, b.printer_id, b.printer_model_key, b.title,
                              b.material, b.color, b.merged_gcode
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
                       ORDER BY b.initial_priority DESC, b.submitted_at ASC, b.id ASC
                       LIMIT 1""",
                    (printer_id, printer["model_key"]),
                )
            )
            if start_print
            else None
        )
        ready_items = (
            _dicts(
                db.execute(
                    """SELECT dbi.part_id, p.submission_id
                       FROM dispatch_batch_items dbi
                       JOIN print_submission_parts p ON p.id = dbi.part_id
                       WHERE dbi.batch_id = ?""",
                    (ready_batch["id"],),
                )
            )
            if ready_batch is not None
            else []
        )

    if ready_batch is not None:
        ready_batch_id = str(ready_batch["id"])
        orig_batch_printer_id = ready_batch["printer_id"]
        with open_db(database_url, auth_token=auth_token) as db:
            claimed_printer = db.execute(
                """UPDATE printers
                   SET status = 'printing', active_batch_id = ?, updated_at = ?
                   WHERE id = ? AND status = 'available' AND held = 0 AND active_batch_id IS NULL""",
                (ready_batch_id, now_iso, printer_id),
            )
            if claimed_printer.rowcount != 1:
                return None
            claimed_batch = db.execute(
                """UPDATE dispatch_batches
                   SET state = 'printing', printer_id = ?, started_at = ?, updated_at = ?
                   WHERE id = ? AND state = 'ready'""",
                (printer_id, now_iso, now_iso, ready_batch_id),
            )
            if claimed_batch.rowcount != 1:
                db.rollback()
                return None
            db.commit()

        def _rollback_ready_claim() -> None:
            with open_db(database_url, auth_token=auth_token) as db:
                db.execute(
                    """UPDATE dispatch_batches
                       SET state = 'ready', printer_id = ?, started_at = NULL, updated_at = ?
                       WHERE id = ? AND state = 'printing'""",
                    (orig_batch_printer_id, _utc_iso(), ready_batch_id),
                )
                db.execute(
                    """UPDATE printers
                       SET status = 'available', active_batch_id = NULL, updated_at = ?
                       WHERE id = ? AND active_batch_id = ?""",
                    (_utc_iso(), printer_id, ready_batch_id),
                )
                db.commit()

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
        with open_db(database_url, auth_token=auth_token) as db:
            for pid in distinct_pids:
                db.execute(
                    """UPDATE print_submission_parts
                       SET lifecycle_status = 'printing', version = version + 1, updated_at = ?
                       WHERE id = ?""",
                    (now_iso, pid),
                )
            for sid in distinct_sids:
                rem = remaining_submission_copies(db, sid)
                sub_status = "printing" if rem == 0 else "queued"
                db.execute(
                    "UPDATE print_submissions SET status = ?, updated_at = ? WHERE id = ?",
                    (sub_status, now_iso, sid),
                )
            printer_gateway.sync_printer_loaded_filament(
                db,
                printer_id,
                str(ready_batch["material"]),
                str(ready_batch["color"]),
                now_iso,
            )
            enqueue_printing_notifications(
                db,
                ready_batch_id,
                now_iso,
                printer_name=str(printer["name"]),
            )
            db.commit()

        return {
            "batch_id": ready_batch_id,
            "submission_id": distinct_sids[0] if distinct_sids else None,
            "title": ready_batch["title"],
            "printer_id": printer_id,
            "remote_path": upload_res.remote_path,
            "started": upload_res.started,
            "item_count": len(ready_items),
        }

    with open_db(database_url, auth_token=auth_token) as db:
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
                          ps.gcode,
                          ps.duration_s,
                          ps.filament_mm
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
        packable_items: list[PackableCopy] = []
        for row in rows:
            copies = int(row.get("copies") or 1)
            if row["lifecycle_status"] == "printing" and copies <= 1:
                continue
            rem_copies = remaining_copy_indices(db, str(row["part_id"]), copies)
            if not rem_copies:
                continue
            if row.get("slice_status") != "completed" or row.get("gcode") is None:
                if not str(row["filename"]).lower().endswith(".stl"):
                    continue
                from .batching.slicer import SlicerUnavailableError
                from .slice_worker import UnsupportedJob, slice_part_for_printer

                try:
                    slice_part_for_printer(db, str(row["part_id"]), str(printer["model_key"]))
                    refreshed = _dict_one(
                        db.execute(
                            """SELECT id AS slice_id, gcode, duration_s, filament_mm
                               FROM part_slices
                               WHERE part_id = ? AND printer_model_key = ? AND status = 'completed'
                                 AND gcode IS NOT NULL""",
                            (row["part_id"], printer["model_key"]),
                        )
                    )
                except (UnsupportedJob, SlicerUnavailableError, ValueError, RuntimeError, OSError) as exc:
                    LOG.warning(
                        "On-demand slicing skipped for part %s on %s: %s",
                        row["part_id"],
                        printer["model_key"],
                        exc,
                    )
                    continue
                if refreshed is None:
                    continue
                slice_id = str(refreshed["slice_id"])
                gcode_bytes = bytes(refreshed["gcode"])
                dur = float(refreshed["duration_s"] or 0.0)
                fil = float(refreshed["filament_mm"] or 0.0)
            else:
                slice_id = str(row["slice_id"])
                gcode_bytes = bytes(row["gcode"])
                dur = float(row["duration_s"] or 0.0)
                fil = float(row["filament_mm"] or 0.0)
            for copy_idx in rem_copies:
                packable_items.append(
                    PackableCopy(
                        submission_id=str(row["submission_id"]),
                        part_id=str(row["part_id"]),
                        copy_index=copy_idx,
                        slice_id=slice_id,
                        filename=str(row["filename"]),
                        title=str(row["title"]),
                        material=str(row["material"]),
                        color=str(row["color"]),
                        profile=str(row["profile"]),
                        gcode_bytes=gcode_bytes,
                        duration_s=dur,
                        filament_mm=fil,
                        created_at=str(row["created_at"]),
                        priority=float(row.get("priority") or 0.0),
                    )
                )
        if not packable_items:
            return None

    # Zero-slice downtime optimization: group cached items by (material, profile, color)
    # and score each candidate plate by priority, loaded-filament match (avoiding spool swaps),
    # packed item count (fewer bed-clearance cycles), and age.
    by_mp: dict[tuple[str, str], dict[str, list[PackableCopy]]] = {}
    for item in packable_items:
        mp = (item.material.strip().lower(), item.profile.strip().lower())
        col = item.color.strip().lower()
        by_mp.setdefault(mp, {}).setdefault(col, []).append(item)

    candidate_buckets: list[list[PackableCopy]] = []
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

    best_packed = None
    best_score: tuple[float, int, int, str] | None = None
    for bucket in candidate_buckets:
        packed_cand = pack_single_plate(
            bucket,
            str(printer["model_key"]),
            bed_x_mm=printer["bed_x_mm"],
            bed_y_mm=printer["bed_y_mm"],
        )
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

    assert best_packed is not None
    packed = best_packed
    anchor = packed.items[0].item
    distinct_part_ids = list(dict.fromkeys(p.item.part_id for p in packed.items))
    distinct_submission_ids = list(dict.fromkeys(p.item.submission_id for p in packed.items))

    batch_id = str(uuid4())
    if start_print:
        with open_db(database_url, auth_token=auth_token) as db:
            claimed = db.execute(
                """UPDATE printers
                   SET status = 'printing', active_batch_id = ?, updated_at = ?
                   WHERE id = ? AND status = 'available' AND held = 0 AND active_batch_id IS NULL""",
                (batch_id, now_iso, printer_id),
            )
            if claimed.rowcount != 1:
                return None
            db.commit()

    def _release_printer_claim() -> None:
        if not start_print:
            return
        with open_db(database_url, auth_token=auth_token) as db:
            db.execute(
                """UPDATE printers
                   SET status = 'available', active_batch_id = NULL, updated_at = ?
                   WHERE id = ? AND active_batch_id = ?""",
                (_utc_iso(), printer_id, batch_id),
            )
            db.commit()

    # Atomically claim all distinct parts in the batch so a concurrent worker run
    # or API dispatch cannot upload the same part twice.
    prev_lifecycles: dict[str, str] = {}
    claimed_part_ids: list[str] = []
    with open_db(database_url, auth_token=auth_token) as db:
        for pid in distinct_part_ids:
            prev_row = db.execute(
                "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?",
                (pid,),
            ).fetchone()
            prev_lifecycles[pid] = str(prev_row[0]) if prev_row else "submitted"
            claimed_part = db.execute(
                """UPDATE print_submission_parts
                   SET lifecycle_status = 'queued', version = version + 1, updated_at = ?
                   WHERE id = ? AND lifecycle_status IN ('submitted', 'requeued', 'printing')""",
                (now_iso, pid),
            )
            if claimed_part.rowcount != 1:
                db.rollback()
                claimed_part_ids.clear()
                break
            claimed_part_ids.append(pid)
        if len(claimed_part_ids) == len(distinct_part_ids):
            db.commit()
    if len(claimed_part_ids) != len(distinct_part_ids):
        _release_printer_claim()
        return None

    def _release_part_claims() -> None:
        with open_db(database_url, auth_token=auth_token) as db:
            for pid in claimed_part_ids:
                db.execute(
                    """UPDATE print_submission_parts
                       SET lifecycle_status = ?, version = version + 1, updated_at = ?
                       WHERE id = ? AND lifecycle_status = 'queued'""",
                    (prev_lifecycles.get(pid, "submitted"), _utc_iso(), pid),
                )
            db.commit()

    try:
        adapter = printer_gateway.get_adapter_for_printer(
            printer_id, database_url, auth_token=auth_token
        )
    except Exception:
        _release_part_claims()
        _release_printer_claim()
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
    gcode_bytes = packed.gcode_bytes

    try:
        upload_res = adapter.upload_gcode(
            gcode_filename, gcode_bytes, start_print=start_print
        )
    except Exception:
        _release_part_claims()
        _release_printer_claim()
        raise
    finally:
        close_fn = getattr(adapter, "close", None)
        if callable(close_fn):
            close_fn()

    batch_state = "printing" if start_print else "ready"
    part_status = "printing" if start_print else "queued"
    batch_color = anchor.color
    if batch_color.strip().lower() == "random":
        for placed in packed.items:
            if placed.item.color.strip().lower() != "random":
                batch_color = placed.item.color
                break
    batch_title = anchor.title
    if len(distinct_submission_ids) > 1:
        batch_title = f"{anchor.title} (+{len(distinct_submission_ids) - 1} more)"

    with open_db(database_url, auth_token=auth_token) as db:
        db.execute(
            """INSERT INTO dispatch_batches (
                   id, printer_id, printer_model_key, title, material, color, profile,
                   state, initial_priority, duration_s, merged_gcode, merged_gcode_sha256,
                   submitted_at, started_at, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)""",
            (
                batch_id,
                printer_id,
                printer["model_key"],
                batch_title,
                anchor.material,
                batch_color,
                anchor.profile,
                batch_state,
                float(packed.duration_s),
                gcode_bytes,
                sha256(gcode_bytes).hexdigest(),
                anchor.created_at,
                now_iso if start_print else None,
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
        for pid in distinct_part_ids:
            db.execute(
                """UPDATE print_submission_parts
                   SET lifecycle_status = ?, version = version + 1, updated_at = ?
                   WHERE id = ?""",
                (part_status, now_iso, pid),
            )
        for sid in distinct_submission_ids:
            rem_copies = remaining_submission_copies(db, sid)
            sub_status = "printing" if (start_print and rem_copies == 0) else "queued"
            db.execute(
                "UPDATE print_submissions SET status = ?, updated_at = ? WHERE id = ?",
                (sub_status, now_iso, sid),
            )
        if start_print:
            printer_gateway.sync_printer_loaded_filament(
                db,
                printer_id,
                anchor.material,
                batch_color,
                now_iso,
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
                    now_iso,
                ),
            )
        if start_print:
            enqueue_printing_notifications(
                db,
                batch_id,
                now_iso,
                printer_name=str(printer["name"]),
            )
        db.commit()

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

    while True:
        tick_once(database_url, auth_token=auth_token, start_print=not args.upload_only)
        if args.once:
            return
        time.sleep(args.poll_seconds)


if __name__ == "__main__":
    main()
