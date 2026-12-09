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
                """SELECT p.id, p.name, p.model_key, p.status, p.held, p.active_batch_id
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

        candidate = _dict_one(
            db.execute(
                """SELECT s.id AS submission_id,
                          s.title,
                          s.created_at,
                          p.id AS part_id,
                          p.filename,
                          p.material,
                          p.color,
                          p.profile,
                          ps.id AS slice_id,
                          ps.gcode,
                          ps.duration_s,
                          ps.filament_mm
                   FROM print_submissions s
                   JOIN print_submission_parts p ON p.submission_id = s.id
                   JOIN part_slices ps ON ps.part_id = p.id AND ps.printer_model_key = ?
                   WHERE s.approval_status = 'approved'
                     AND s.status IN ('submitted', 'slicing', 'queued', 'printing')
                     AND p.lifecycle_status IN ('submitted', 'requeued')
                     AND ps.status = 'completed'
                     AND ps.gcode IS NOT NULL
                     AND NOT EXISTS (
                         SELECT 1
                         FROM dispatch_batch_items dbi
                         JOIN dispatch_batches b ON b.id = dbi.batch_id
                         WHERE dbi.part_id = p.id
                           AND b.state NOT IN ('failed', 'canceled')
                     )
                   ORDER BY s.priority DESC, s.created_at ASC, p.position ASC
                   LIMIT 1""",
                (printer["model_key"],),
            )
        )
        if candidate is None:
            return None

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

    # Atomically claim the part so a concurrent worker run or API dispatch
    # cannot upload the same part twice. 'requeued' parts are re-dispatchable.
    with open_db(database_url, auth_token=auth_token) as db:
        prev_row = db.execute(
            "SELECT lifecycle_status FROM print_submission_parts WHERE id = ?",
            (str(candidate["part_id"]),),
        ).fetchone()
        prev_lifecycle = str(prev_row[0]) if prev_row else "submitted"
        claimed_part = db.execute(
            """UPDATE print_submission_parts
               SET lifecycle_status = 'queued', version = version + 1, updated_at = ?
               WHERE id = ? AND lifecycle_status IN ('submitted', 'requeued')""",
            (now_iso, str(candidate["part_id"])),
        )
        part_claimed = claimed_part.rowcount == 1
        if part_claimed:
            db.commit()
    if not part_claimed:
        _release_printer_claim()
        return None

    def _release_part_claim() -> None:
        with open_db(database_url, auth_token=auth_token) as db:
            db.execute(
                """UPDATE print_submission_parts
                   SET lifecycle_status = ?, version = version + 1, updated_at = ?
                   WHERE id = ? AND lifecycle_status = 'queued'""",
                (prev_lifecycle, _utc_iso(), str(candidate["part_id"])),
            )
            db.commit()

    try:
        adapter = printer_gateway.get_adapter_for_printer(
            printer_id, database_url, auth_token=auth_token
        )
    except Exception:
        _release_part_claim()
        _release_printer_claim()
        raise

    stem = "".join(
        ch if (ch.isalnum() or ch in ("-", "_")) else "_"
        for ch in Path(str(candidate["filename"])).stem
    ).strip("_") or "print"
    submission_id = str(candidate["submission_id"])
    part_prefix = str(candidate["part_id"])[:8]
    gcode_filename = f"{stem}_{part_prefix}.gcode"
    gcode_bytes = bytes(candidate["gcode"])

    try:
        upload_res = adapter.upload_gcode(
            gcode_filename, gcode_bytes, start_print=start_print
        )
    except Exception:
        _release_part_claim()
        _release_printer_claim()
        raise
    finally:
        close_fn = getattr(adapter, "close", None)
        if callable(close_fn):
            close_fn()

    batch_state = "printing" if start_print else "ready"
    part_status = "printing" if start_print else "queued"
    part_id = str(candidate["part_id"])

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
                candidate["title"],
                candidate["material"],
                candidate["color"],
                candidate["profile"],
                batch_state,
                float(candidate["duration_s"] or 0.0),
                gcode_bytes,
                sha256(gcode_bytes).hexdigest(),
                candidate["created_at"],
                now_iso if start_print else None,
                now_iso,
                now_iso,
            ),
        )
        db.execute(
            """INSERT INTO dispatch_batch_items (
                   batch_id, part_id, copy_index, part_slice_id, width_mm, height_mm, rotated_90
               ) VALUES (?, ?, 0, ?, 0, 0, 0)""",
            (batch_id, part_id, candidate["slice_id"]),
        )
        remaining_parts_row = db.execute(
            """SELECT count(*)
               FROM print_submission_parts p
               WHERE p.submission_id = ?
                 AND NOT EXISTS (
                     SELECT 1
                     FROM dispatch_batch_items dbi
                     JOIN dispatch_batches b ON b.id = dbi.batch_id
                     WHERE dbi.part_id = p.id
                       AND b.state NOT IN ('failed', 'canceled')
                 )""",
            (submission_id,),
        ).fetchone()
        remaining_parts = int(remaining_parts_row[0]) if remaining_parts_row else 0
        sub_status = "printing" if (start_print and remaining_parts == 0) else "queued"
        db.execute(
            "UPDATE print_submissions SET status = ?, updated_at = ? WHERE id = ?",
            (sub_status, now_iso, submission_id),
        )
        db.execute(
            """UPDATE print_submission_parts
               SET lifecycle_status = ?, version = version + 1, updated_at = ?
               WHERE id = ?""",
            (part_status, now_iso, part_id),
        )
        if start_print:
            printer_gateway.sync_printer_loaded_filament(
                db,
                printer_id,
                candidate["material"],
                candidate["color"],
                now_iso,
            )
        db.execute(
            """INSERT INTO audit_events (
                   member_id, event_type, entity_type, entity_id, details, created_at
               ) VALUES (NULL, 'submission_dispatched', 'submission', ?, ?, ?)""",
            (
                submission_id,
                json.dumps(
                    {
                        "worker": "dispatch_worker",
                        "printer_id": printer_id,
                        "batch_id": batch_id,
                        "remote_path": upload_res.remote_path,
                        "started": upload_res.started,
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
        "Dispatched %r (%s) to %s -> %s (started=%s)",
        candidate["title"],
        submission_id,
        printer_id,
        upload_res.remote_path,
        upload_res.started,
    )
    return {
        "batch_id": batch_id,
        "submission_id": submission_id,
        "title": candidate["title"],
        "printer_id": printer_id,
        "remote_path": upload_res.remote_path,
        "started": upload_res.started,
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
