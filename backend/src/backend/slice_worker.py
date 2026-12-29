"""Private Turso/libSQL-backed worker for a single uploaded STL per submission.

Jobs are queued into ``part_slices`` for the target printer model key. Claims
use leases and fencing tokens to prevent stale workers from publishing results.
This module does not dispatch prints or expose customer data over HTTP.
"""

from __future__ import annotations

import argparse
import inspect
import json
import logging
import math
import signal
import struct
import threading
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import UUID, uuid4

from dotenv import load_dotenv

from backend.batching.gcode import parse_gcode
from backend.batching.pipeline import PRINTER_PLATES
from backend.batching.slicer import (
    MACHINE_PRESETS,
    SliceError,
    SlicerUnavailableError,
    apply_filament_profile_overrides,
    default_profiles_dir,
    filament_preset_for_material,
    find_orca_slicer,
    machine_preset_for_printer,
    normalize_printer_name,
    resolve_filament_profile,
    slice_stl,
)
from backend.batching.stl import load_stl
from backend.db import get_database_config, open_db
from backend.priority_scheduling import (
    PriorityPolicy,
    QueuedJob,
    StaffShift,
    eligible_jobs,
)
from backend.submissions import PartSettings

LOG = logging.getLogger(__name__)
MAX_GCODE_BYTES = 50 * 1024 * 1024
IDENTITY = [1, 0, 0, 0, 1, 0, 0, 0, 1]


class UnsupportedJob(ValueError):
    """A request cannot be handled by this worker."""


def _utc_iso(value: datetime | None = None) -> str:
    dt = datetime.now(UTC) if value is None else value.astimezone(UTC)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_aware_timestamp(raw: str) -> datetime:
    ts = datetime.fromisoformat(raw)
    if ts.tzinfo is None or ts.utcoffset() is None:
        raise ValueError("Timestamps must include a timezone offset")
    return ts


def _load_material_filament_profile(db, material: str) -> dict[str, Any]:
    row = db.execute(
        "SELECT filament_profile FROM materials WHERE LOWER(name) = LOWER(?) LIMIT 1",
        (material or "PLA",),
    ).fetchone()
    raw = row[0] if row else None
    return resolve_filament_profile(material or "PLA", raw)


def _prepare_slice_configs(
    workdir: Path,
    *,
    printer: str,
    profile: str,
    material: str,
    filament_profile: dict[str, Any],
    supports: str | None = None,
    support_angle: int | None = None,
    infill_percent: int | None = None,
) -> tuple[str, str, str]:
    profiles_dir = default_profiles_dir()
    machine_file = profiles_dir / machine_preset_for_printer(printer)
    process_file = profiles_dir / f"{profile}.process.json"

    proc_data = json.loads(process_file.read_text(encoding="utf-8"))
    proc_modified = False
    if supports in ("tree", "normal"):
        proc_data["enable_support"] = "1"
        proc_data["support_type"] = (
            "tree(auto)" if supports == "tree" else "normal(auto)"
        )
        proc_modified = True
    elif supports == "none":
        proc_data["enable_support"] = "0"
        proc_modified = True
    if support_angle is not None:
        proc_data["support_threshold_angle"] = str(int(support_angle))
        proc_modified = True
    if infill_percent is not None:
        proc_data["sparse_infill_density"] = f"{int(infill_percent)}%"
        proc_modified = True
    if filament_profile.get("bed_type") and proc_data.get("curr_bed_type") != filament_profile["bed_type"]:
        proc_data["curr_bed_type"] = filament_profile["bed_type"]
        proc_modified = True

    if proc_modified:
        custom_proc = workdir / f"{profile}.custom.process.json"
        custom_proc.write_text(json.dumps(proc_data), encoding="utf-8")
        settings_arg = f"{machine_file};{custom_proc}"
    else:
        settings_arg = f"{machine_file};{process_file}"

    base_filament_path = filament_preset_for_material(
        material, preset=filament_profile.get("preset")
    )
    base_filament_data = json.loads(base_filament_path.read_text(encoding="utf-8"))
    custom_filament_data = apply_filament_profile_overrides(
        base_filament_data, filament_profile
    )
    custom_filament = workdir / "custom.filament.json"
    custom_filament.write_text(json.dumps(custom_filament_data), encoding="utf-8")
    return str(profiles_dir), settings_arg, str(custom_filament)


def _invoke_slicer(slicer_fn, stl_path: Path, output_dir: Path, **kwargs: Any) -> Path:
    sig = inspect.signature(slicer_fn)
    accepts_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    filtered = (
        kwargs
        if accepts_var_kw
        else {k: v for k, v in kwargs.items() if k in sig.parameters}
    )
    return slicer_fn(stl_path, output_dir, **filtered)


def _printer(printer: str) -> str:
    key = normalize_printer_name(printer)
    if key not in MACHINE_PRESETS or key not in PRINTER_PLATES:
        raise ValueError(f"Unsupported printer: {printer}")
    return key


def _validate_part(filename: str, settings: dict) -> PartSettings:
    raw_copies = settings.get("copies", 1)
    if not isinstance(raw_copies, int) or isinstance(raw_copies, bool) or raw_copies < 1 or raw_copies > 100:
        raise UnsupportedJob("copies must be between 1 and 100")
    normalized = dict(settings)
    normalized["copies"] = 1
    part = PartSettings.model_validate(normalized)
    part = part.model_copy(update={"copies": raw_copies})
    unsupported = []
    if Path(filename).suffix.lower() != ".stl":
        unsupported.append("only STL is supported")
    if part.material.strip().lower() != "pla":
        unsupported.append("only PLA is supported by the pinned profiles")
    if part.supports != "operator" or part.supportAngle is not None:
        unsupported.append("support overrides are not supported")
    if part.units != "mm" or part.scalePercent != 100:
        unsupported.append("unit and scale transforms are not supported")
    if part.mirror or part.rotation != IDENTITY:
        unsupported.append("mirror and rotation transforms are not supported")
    if unsupported:
        raise UnsupportedJob("; ".join(unsupported))
    # Color is a physical filament selection, not a slicer setting. It remains
    # attached to the original request for the operator.
    return part


def _enqueue_pending_slices(
    db, printer: str, now_iso: str, *, require_approval: bool = False
) -> None:
    approval_clause = "AND s.approval_status = 'approved'" if require_approval else ""
    rows = db.execute(
        f"""SELECT p.id
           FROM print_submission_parts p
           JOIN print_submissions s ON s.id = p.submission_id
           LEFT JOIN part_slices ps
             ON ps.part_id = p.id AND ps.printer_model_key = ?
           WHERE ps.id IS NULL
             AND s.approval_status != 'rejected'
             {approval_clause}""",
        (printer,),
    ).fetchall()
    for (part_id,) in rows:
        db.execute(
            """INSERT INTO part_slices
                   (id, part_id, printer_model_key, status, attempts, created_at, updated_at)
               VALUES (?, ?, ?, 'pending', 0, ?, ?)
               ON CONFLICT (part_id, printer_model_key) DO NOTHING""",
            (str(uuid4()), part_id, printer, now_iso, now_iso),
        )


def _transform_stl_with_dimensions(
    model_bytes: bytes,
    *,
    units: str = "mm",
    scale_percent: float = 100.0,
    mirror: bool = False,
    rotation: list[float] | None = None,
) -> tuple[bytes, tuple[float, float, float]]:
    """Apply units, scale, mirror, and 3x3 rotation; return binary STL and (dx, dy, dz)."""
    unit_scale = {"mm": 1.0, "m": 1000.0, "in": 25.4}.get(units, 1.0)
    scale = unit_scale * (float(scale_percent) / 100.0)
    rot = rotation if rotation and len(rotation) == 9 else IDENTITY
    if not math.isfinite(scale) or not all(math.isfinite(float(r)) for r in rot):
        raise ValueError("STL transform parameters must be finite")

    with TemporaryDirectory(prefix="printhive-stl-xf-") as tmpdir:
        src = Path(tmpdir) / "in.stl"
        src.write_bytes(model_bytes)
        mesh = load_stl(src)

    transformed: list[
        tuple[
            tuple[float, float, float],
            tuple[float, float, float],
            tuple[float, float, float],
        ]
    ] = []
    min_x = min_y = min_z = math.inf
    max_x = max_y = max_z = -math.inf
    for tri in mesh.triangles:
        pts: list[tuple[float, float, float]] = []
        for vx, vy, vz in tri:
            if not (math.isfinite(vx) and math.isfinite(vy) and math.isfinite(vz)):
                raise ValueError("STL contains non-finite vertex coordinates")
            sx = vx * scale * (-1.0 if mirror else 1.0)
            sy = vy * scale
            sz = vz * scale
            rx = rot[0] * sx + rot[1] * sy + rot[2] * sz
            ry = rot[3] * sx + rot[4] * sy + rot[5] * sz
            rz = rot[6] * sx + rot[7] * sy + rot[8] * sz
            if not (math.isfinite(rx) and math.isfinite(ry) and math.isfinite(rz)):
                raise ValueError("STL contains non-finite vertex coordinates")
            min_x = min(min_x, rx)
            min_y = min(min_y, ry)
            min_z = min(min_z, rz)
            max_x = max(max_x, rx)
            max_y = max(max_y, ry)
            max_z = max(max_z, rz)
            pts.append((rx, ry, rz))
        if mirror:
            transformed.append((pts[0], pts[2], pts[1]))
        else:
            transformed.append((pts[0], pts[1], pts[2]))

    z_shift = -min_z if math.isfinite(min_z) else 0.0
    header = b"PrintHive Transformed Binary STL".ljust(80, b"\x00")
    chunks = [header, struct.pack("<I", len(transformed))]
    for p0, p1, p2 in transformed:
        q0 = (p0[0], p0[1], p0[2] + z_shift)
        q1 = (p1[0], p1[1], p1[2] + z_shift)
        q2 = (p2[0], p2[1], p2[2] + z_shift)
        ux, uy, uz = q1[0] - q0[0], q1[1] - q0[1], q1[2] - q0[2]
        vx, vy, vz = q2[0] - q0[0], q2[1] - q0[1], q2[2] - q0[2]
        nx = uy * vz - uz * vy
        ny = uz * vx - ux * vz
        nz = ux * vy - uy * vx
        norm_len = math.sqrt(nx * nx + ny * ny + nz * nz)
        if norm_len > 0:
            nx, ny, nz = nx / norm_len, ny / norm_len, nz / norm_len
        chunks.append(struct.pack("<12fH", nx, ny, nz, *q0, *q1, *q2, 0))
    dimensions = (max_x - min_x, max_y - min_y, max_z - min_z)
    return b"".join(chunks), dimensions


def transform_stl_bytes(
    model_bytes: bytes,
    *,
    units: str = "mm",
    scale_percent: float = 100.0,
    mirror: bool = False,
    rotation: list[float] | None = None,
) -> bytes:
    """Apply units, scale, mirror, and 3x3 rotation to an STL and ground min_z at 0."""
    xf_bytes, _dimensions = _transform_stl_with_dimensions(
        model_bytes,
        units=units,
        scale_percent=scale_percent,
        mirror=mirror,
        rotation=rotation,
    )
    return xf_bytes


def slice_part_for_printer(
    db,
    part_id: str,
    printer_model_key: str,
    *,
    slicer=None,
    claim_token: str | None = None,
) -> dict[str, Any]:
    """Slice one part (with operator transforms & support overrides) and cache in part_slices."""
    if slicer is None:
        slicer = slice_stl
    printer = _printer(printer_model_key)
    row = db.execute(
        """SELECT filename, profile, material, color, supports, support_angle, infill_percent,
                  units, scale_percent, copies, mirror, rotation, model
           FROM print_submission_parts
           WHERE id = ?""",
        (part_id,),
    ).fetchone()
    if row is None:
        raise UnsupportedJob("Part not found")
    (
        filename,
        profile,
        _material,
        _color,
        supports,
        support_angle,
        infill_percent,
        units,
        scale_percent,
        _copies,
        mirror,
        rotation_raw,
        model_blob,
    ) = row
    if Path(str(filename)).suffix.lower() != ".stl":
        raise UnsupportedJob("Server slicing currently supports .stl files only.")

    rotation = (
        json.loads(rotation_raw)
        if isinstance(rotation_raw, str)
        else (rotation_raw or IDENTITY)
    )
    xf_bytes, dimensions = _transform_stl_with_dimensions(
        bytes(model_blob),
        units=str(units or "mm"),
        scale_percent=float(scale_percent or 100.0),
        mirror=bool(mirror),
        rotation=[float(v) for v in rotation],
    )

    with TemporaryDirectory(prefix="printhive-slice-op-") as directory:
        workdir = Path(directory)
        stl_path = workdir / "model.stl"
        stl_path.write_bytes(xf_bytes)
        if not all(math.isfinite(val) and val > 0 for val in dimensions):
            raise UnsupportedJob("STL must have finite, positive dimensions")
        plate = PRINTER_PLATES[printer]
        x, y, z = dimensions
        if z > plate.max_z or not (
            (x <= plate.width and y <= plate.height)
            or (y <= plate.width and x <= plate.height)
        ):
            raise UnsupportedJob("Transformed STL exceeds the printer build volume")

        filament_profile = _load_material_filament_profile(
            db, str(_material or "PLA")
        )
        datadir_arg, settings_arg, filaments_arg = _prepare_slice_configs(
            workdir,
            printer=printer,
            profile=str(profile),
            material=str(_material or "PLA"),
            filament_profile=filament_profile,
            supports=supports,
            support_angle=support_angle,
            infill_percent=infill_percent,
        )

        output = _invoke_slicer(
            slicer,
            stl_path,
            workdir / "output",
            settings=settings_arg,
            datadir=datadir_arg,
            filaments=filaments_arg,
            material=str(_material or "PLA"),
            profile=str(profile),
            printer=printer,
            working_dir=workdir,
        )
        if Path(output).stat().st_size > MAX_GCODE_BYTES:
            raise UnsupportedJob("G-code exceeds the 50 MB worker limit")
        gcode = Path(output).read_bytes()
        parsed = parse_gcode(gcode.decode("utf-8"))
        if parsed.footprint is None:
            raise UnsupportedJob("Slicer output has no extrusion footprint")
        duration = parsed.duration_s
        if duration is None or not math.isfinite(duration) or duration <= 0:
            raise UnsupportedJob("Slicer did not produce a positive estimated duration")
        filament_mm = (
            float(parsed.filament_mm)
            if (parsed.filament_mm is not None and math.isfinite(parsed.filament_mm) and parsed.filament_mm >= 0)
            else 0.0
        )

        min_x, min_y, max_x, max_y = parsed.footprint
        now_iso = _utc_iso()
        gcode_sha = sha256(gcode).hexdigest()
        existing = db.execute(
            "SELECT id FROM part_slices WHERE part_id = ? AND printer_model_key = ?",
            (part_id, printer),
        ).fetchone()
        if existing:
            if claim_token is not None:
                cur = db.execute(
                    """UPDATE part_slices
                       SET status = 'completed',
                           gcode = ?,
                           gcode_sha256 = ?,
                           duration_s = ?,
                           filament_mm = ?,
                           footprint_min_x = ?,
                           footprint_min_y = ?,
                           footprint_max_x = ?,
                           footprint_max_y = ?,
                           layer_count = ?,
                           claim_token = NULL,
                           lease_until = NULL,
                           error = NULL,
                           updated_at = ?
                       WHERE id = ? AND status = 'processing' AND claim_token = ?
                         AND lease_until > ?""",
                    (
                        gcode,
                        gcode_sha,
                        float(duration),
                        float(filament_mm),
                        min_x,
                        min_y,
                        max_x,
                        max_y,
                        len(parsed.layers),
                        now_iso,
                        existing[0],
                        claim_token,
                        now_iso,
                    ),
                )
                if cur.rowcount != 1:
                    raise UnsupportedJob("Slice lease was lost before completion")
            else:
                db.execute(
                    """UPDATE part_slices
                       SET status = 'completed',
                           gcode = ?,
                           gcode_sha256 = ?,
                           duration_s = ?,
                           filament_mm = ?,
                           footprint_min_x = ?,
                           footprint_min_y = ?,
                           footprint_max_x = ?,
                           footprint_max_y = ?,
                           layer_count = ?,
                           claim_token = NULL,
                           lease_until = NULL,
                           error = NULL,
                           updated_at = ?
                       WHERE id = ?""",
                    (
                        gcode,
                        gcode_sha,
                        float(duration),
                        float(filament_mm),
                        min_x,
                        min_y,
                        max_x,
                        max_y,
                        len(parsed.layers),
                        now_iso,
                        existing[0],
                    ),
                )
        else:
            db.execute(
                """INSERT INTO part_slices (
                       id, part_id, printer_model_key, status, gcode, gcode_sha256,
                       duration_s, filament_mm, footprint_min_x, footprint_min_y,
                       footprint_max_x, footprint_max_y, layer_count, created_at, updated_at
                   ) VALUES (?, ?, ?, 'completed', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(uuid4()),
                    part_id,
                    printer,
                    gcode,
                    gcode_sha,
                    float(duration),
                    float(filament_mm),
                    min_x,
                    min_y,
                    max_x,
                    max_y,
                    len(parsed.layers),
                    now_iso,
                    now_iso,
                ),
            )
        db.execute(
            """UPDATE print_submission_parts
               SET bbox_x_mm = ?, bbox_y_mm = ?, bbox_z_mm = ?, updated_at = ?
               WHERE id = ?""",
            (x, y, z, now_iso, part_id),
        )
        db.commit()
        return {
            "gcode": gcode,
            "filename": str(filename),
            "duration_s": float(duration),
            "filament_mm": float(filament_mm),
        }


def process_one(
    database_url: str,
    printer: str = "prusa-core-one-plus",
    *,
    auth_token: str | None = None,
    lease_seconds: int = 1500,
    slicer=slice_stl,
    require_approval: bool = False,
    apply_transforms: bool = False,
) -> UUID | None:
    """Claim and process one job; return its submission ID or None when idle.

    The lease must exceed both of the slicer's 600-second attempts. A crashed worker's
    claim expires and another worker can retry it. Failed jobs are not retried
    automatically; an operator can reset them to pending after correcting the
    issue. A token fences updates from a worker whose lease was reclaimed.
    """
    printer = _printer(printer)
    if lease_seconds <= 1200:
        raise ValueError("lease_seconds must exceed both 600 second slicer attempts")
    token = str(uuid4())
    now_dt = datetime.now(UTC)
    now_iso = _utc_iso(now_dt)
    lease_iso = _utc_iso(now_dt + timedelta(seconds=lease_seconds))

    approval_clause = (
        "AND s.approval_status = 'approved'" if require_approval else ""
    )
    with open_db(database_url, auth_token=auth_token) as db:
        _enqueue_pending_slices(db, printer, now_iso, require_approval=require_approval)
        claimed = db.execute(
            f"""UPDATE part_slices
               SET status = 'processing',
                   claim_token = ?,
                   lease_until = ?,
                   attempts = attempts + 1,
                   updated_at = ?,
                   error = NULL,
                   gcode = NULL,
                   gcode_sha256 = NULL,
                   duration_s = NULL,
                   filament_mm = NULL,
                   footprint_min_x = NULL,
                   footprint_min_y = NULL,
                   footprint_max_x = NULL,
                   footprint_max_y = NULL,
                   layer_count = NULL
               WHERE id = (
                   SELECT ps.id
                   FROM part_slices ps
                   JOIN print_submission_parts p ON p.id = ps.part_id
                   JOIN print_submissions s ON s.id = p.submission_id
                   WHERE ps.printer_model_key = ?
                     AND s.approval_status != 'rejected'
                     {approval_clause}
                     AND (
                         ps.status = 'pending'
                         OR (ps.status = 'processing' AND ps.lease_until < ?)
                     )
                   ORDER BY s.created_at, s.id, p.position
                   LIMIT 1
               )
               RETURNING id, part_id""",
            (token, lease_iso, now_iso, printer, now_iso),
        ).fetchone()
        if claimed is None:
            return None
        slice_id, part_id = claimed
        sub_row = db.execute(
            "SELECT submission_id FROM print_submission_parts WHERE id = ?",
            (part_id,),
        ).fetchone()
        if sub_row is None:
            return None
        submission_id = sub_row[0]

    try:
        if apply_transforms:
            with open_db(database_url, auth_token=auth_token) as db:
                slice_part_for_printer(
                    db, str(part_id), printer, slicer=slicer, claim_token=token
                )
            return UUID(submission_id)

        with open_db(database_url, auth_token=auth_token) as db:
            count = db.execute(
                "SELECT count(*) FROM print_submission_parts WHERE submission_id = ?",
                (submission_id,),
            ).fetchone()[0]
            if count != 1:
                raise UnsupportedJob("only submissions with one part are supported")
            row = db.execute(
                """SELECT filename, profile, material, color, supports, support_angle, infill_percent,
                          units, scale_percent, copies, mirror, rotation, model
                   FROM print_submission_parts
                   WHERE id = ?""",
                (part_id,),
            ).fetchone()
            filament_profile = _load_material_filament_profile(
                db, str(row[2] or "PLA")
            )
        (
            filename,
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
            model,
        ) = row
        settings = {
            "profile": profile,
            "material": material,
            "color": color,
            "supports": supports,
            "supportAngle": support_angle,
            "units": units,
            "scalePercent": scale_percent,
            "copies": copies,
            "mirror": bool(mirror),
            "rotation": json.loads(rotation) if isinstance(rotation, str) else rotation,
        }
        part = _validate_part(filename, settings)
        with TemporaryDirectory(prefix="printhive-slice-") as directory:
            workdir = Path(directory)
            path = workdir / "model.stl"
            path.write_bytes(bytes(model))
            mesh = load_stl(path)
            if not all(
                math.isfinite(v)
                for triangle in mesh.triangles
                for vertex in triangle
                for v in vertex
            ):
                raise UnsupportedJob("STL contains non-finite coordinates")
            dimensions = mesh.dimensions
            if not all(math.isfinite(val) and val > 0 for val in dimensions):
                raise UnsupportedJob("STL must have finite, positive dimensions")
            plate = PRINTER_PLATES[printer]
            x, y, z = dimensions
            if z > plate.max_z or not (
                (x <= plate.width and y <= plate.height)
                or (y <= plate.width and x <= plate.height)
            ):
                raise UnsupportedJob("STL exceeds the printer build volume")
            datadir_arg, settings_arg, filaments_arg = _prepare_slice_configs(
                workdir,
                printer=printer,
                profile=part.profile,
                material=part.material,
                filament_profile=filament_profile,
                infill_percent=infill_percent,
            )
            output = _invoke_slicer(
                slicer,
                path,
                workdir / "output",
                settings=settings_arg,
                datadir=datadir_arg,
                filaments=filaments_arg,
                material=part.material,
                profile=part.profile,
                printer=printer,
                working_dir=workdir,
            )
            if Path(output).stat().st_size > MAX_GCODE_BYTES:
                raise UnsupportedJob("G-code exceeds the 50 MB worker limit")
            gcode = Path(output).read_bytes()
            parsed = parse_gcode(gcode.decode("utf-8"))
            if parsed.footprint is None:
                raise UnsupportedJob("slicer output has no extrusion footprint")
            duration = parsed.duration_s
            if duration is None or not math.isfinite(duration) or duration <= 0:
                raise UnsupportedJob(
                    "slicer did not produce a positive estimated duration"
                )
            min_x, min_y, max_x, max_y = parsed.footprint
            gcode_sha256 = sha256(gcode).hexdigest()
        done_iso = _utc_iso()
        with open_db(database_url, auth_token=auth_token) as db:
            updated = db.execute(
                """UPDATE part_slices
                   SET status = 'completed',
                       gcode = ?,
                       gcode_sha256 = ?,
                       duration_s = ?,
                       filament_mm = ?,
                       footprint_min_x = ?,
                       footprint_min_y = ?,
                       footprint_max_x = ?,
                       footprint_max_y = ?,
                       layer_count = ?,
                       claim_token = NULL,
                       lease_until = NULL,
                       updated_at = ?
                   WHERE id = ? AND status = 'processing' AND claim_token = ?
                     AND lease_until > ?
                   RETURNING id""",
                (
                    gcode,
                    gcode_sha256,
                    duration,
                    parsed.filament_mm,
                    min_x,
                    min_y,
                    max_x,
                    max_y,
                    len(parsed.layers),
                    done_iso,
                    slice_id,
                    token,
                    done_iso,
                ),
            ).fetchone()
            if updated is None:
                LOG.warning("Slice claim expired before completion")
                return None
            db.execute(
                """UPDATE print_submission_parts
                   SET bbox_x_mm = ?, bbox_y_mm = ?, bbox_z_mm = ?
                   WHERE id = ?""",
                (x, y, z, part_id),
            )
        LOG.info(
            "Prepared submission %s for %s (%g seconds estimated)",
            submission_id,
            printer,
            duration,
        )
    except (ValueError, OSError, SliceError, SlicerUnavailableError) as exc:
        # Avoid storing paths, subprocess output, model contents or customer data.
        if isinstance(exc, UnsupportedJob):
            message = str(exc)[:500]
        else:
            message = (
                f"Slicing failed ({type(exc).__name__}); "
                "inspect worker configuration and model."
            )
        fail_iso = _utc_iso()
        with open_db(database_url, auth_token=auth_token) as db:
            updated = db.execute(
                """UPDATE part_slices
                   SET status = 'failed',
                       error = ?,
                       claim_token = NULL,
                       lease_until = NULL,
                       updated_at = ?
                   WHERE id = ? AND status = 'processing' AND claim_token = ?
                     AND lease_until > ?
                   RETURNING id""",
                (message, fail_iso, slice_id, token, fail_iso),
            ).fetchone()
            if updated is None:
                LOG.warning("Slice claim expired before failure was recorded")
                return None
        LOG.warning("Submission %s failed: %s", submission_id, message)
    return UUID(submission_id)


def eligibility(
    database_url: str,
    printer: str,
    shifts: list[StaffShift],
    *,
    now: datetime,
    policy: PriorityPolicy,
    auth_token: str | None = None,
) -> tuple[QueuedJob, ...]:
    """Read completed jobs for a printer and rank those fitting staffed time.

    Initial priority is zero until an authoritative priority source is defined.
    This read-only decision neither reserves nor dispatches jobs.
    """
    printer = _printer(printer)
    with open_db(database_url, auth_token=auth_token) as db:
        rows = db.execute(
            """SELECT s.id, s.created_at, s.priority, ps.duration_s * p.copies
               FROM part_slices ps
               JOIN print_submission_parts p ON p.id = ps.part_id
               JOIN print_submissions s ON s.id = p.submission_id
               WHERE ps.status = 'completed'
                 AND ps.printer_model_key = ?
                 AND s.approval_status = 'approved'
                 AND (
                     SELECT count(*)
                     FROM print_submission_parts p2
                     WHERE p2.submission_id = s.id
                 ) = 1""",
            (printer,),
        ).fetchall()
    jobs = (
        QueuedJob(
            str(job_id),
            datetime.fromisoformat(created),
            float(priority or 0.0),
            duration,
        )
        for job_id, created, priority, duration in rows
    )
    return eligible_jobs(jobs, shifts, now=now, policy=policy)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Slice queued PrintHive submissions")
    parser.add_argument("--printer", default="prusa-core-one-plus")
    parser.add_argument(
        "--eligible",
        action="store_true",
        help="evaluate completed jobs instead of slicing",
    )
    parser.add_argument("--shift-start", help="ISO 8601 shift start with timezone")
    parser.add_argument("--shift-end", help="ISO 8601 shift end with timezone")
    parser.add_argument(
        "--now", help="ISO 8601 evaluation time with timezone (default: now)"
    )
    parser.add_argument(
        "--aging-per-hour", type=float, help="priority points per waiting hour"
    )
    parser.add_argument(
        "--once", action="store_true", help="process at most one job and exit"
    )
    parser.add_argument(
        "--require-approval",
        action="store_true",
        help="only slice submissions with approval_status = 'approved'",
    )
    parser.add_argument(
        "--apply-transforms",
        action="store_true",
        help="apply rotation, mirror, scale, and support overrides before slicing",
    )
    parser.add_argument("--poll-seconds", type=float, default=5.0)
    args = parser.parse_args(argv)
    if not math.isfinite(args.poll_seconds) or args.poll_seconds <= 0:
        parser.error("--poll-seconds must be positive and finite")
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    try:
        database_url, auth_token = get_database_config()
    except RuntimeError as exc:
        parser.error(str(exc))
    try:
        printer = _printer(args.printer)
    except ValueError as exc:
        parser.error(str(exc))
    if args.eligible:
        if not (args.shift_start and args.shift_end) or args.aging_per_hour is None:
            parser.error(
                "--eligible requires --shift-start, --shift-end and --aging-per-hour"
            )
        try:
            shift_start = _parse_aware_timestamp(args.shift_start)
            shift_end = _parse_aware_timestamp(args.shift_end)
            now = (
                _parse_aware_timestamp(args.now)
                if args.now is not None
                else datetime.now(UTC)
            )
            shift = StaffShift(shift_start, shift_end)
            policy = PriorityPolicy(args.aging_per_hour)
            for job in eligibility(
                database_url,
                printer,
                [shift],
                now=now,
                policy=policy,
                auth_token=auth_token,
            ):
                print(f"{job.job_id} {job.duration_s:g}")
        except ValueError as exc:
            parser.error(str(exc))
        return
    if not find_orca_slicer():
        parser.error("Orca Slicer CLI not found; set PRINTHIVE_ORCA_SLICER")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    stop_event = threading.Event()
    prev_handlers: dict[int, Any] = {}

    def _handle_stop(signum: int, _frame: Any) -> None:
        LOG.info("Received signal %s; shutting down slice worker cleanly", signum)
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
                if args.require_approval or args.apply_transforms:
                    job_id = process_one(
                        database_url,
                        printer,
                        auth_token=auth_token,
                        require_approval=args.require_approval,
                        apply_transforms=args.apply_transforms,
                    )
                else:
                    job_id = process_one(
                        database_url,
                        printer,
                        auth_token=auth_token,
                    )
                backoff = 0.0
            except Exception:
                LOG.exception("Slice worker iteration failed")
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
            if job_id is None:
                stop_event.wait(args.poll_seconds)
    finally:
        for sig, handler in prev_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass


if __name__ == "__main__":
    main()
