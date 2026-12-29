"""Shared copy-level tracking and single-plate slice-once packing helpers."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .batching.gcode import GcodeFormatError, ParsedGcode, parse_gcode
from .batching.merge import (
    IncompatibleLayersError,
    PlacedPart,
    _layer_grid,
    merge_parts,
)
from .batching.packing import Placement, PlatePacker, Rect
from .batching.pipeline import plate_for_printer

ACTIVE_BATCH_STATES = ("ready", "dispatch_pending", "printing", "awaiting_clearance")


def remaining_copy_indices(db: Any, part_id: str, copies: int) -> list[int]:
    """Return copy_index values in ``0..copies-1`` that still need to be printed.

    A copy is considered satisfied or in-flight if it belongs to a batch in an
    active state (``ready``, ``dispatch_pending``, ``printing``,
    ``awaiting_clearance``) or a ``completed`` batch where its outcome was not
    a requeueable failure (i.e. ``NULL``, ``'success'``, or ``'model'``).
    """

    total = max(1, int(copies or 1))
    rows = db.execute(
        """SELECT dbi.copy_index, b.state, dbi.outcome
           FROM dispatch_batch_items dbi
           JOIN dispatch_batches b ON b.id = dbi.batch_id
           WHERE dbi.part_id = ?""",
        (part_id,),
    ).fetchall()
    satisfied: set[int] = set()
    for copy_idx, state, outcome in rows:
        idx = int(copy_idx or 0)
        st = str(state or "")
        out = None if outcome is None else str(outcome)
        if st in ACTIVE_BATCH_STATES or (
            st == "completed" and (out is None or out in ("success", "model"))
        ):
            satisfied.add(idx)
    return [i for i in range(total) if i not in satisfied]


def remaining_submission_copies(db: Any, submission_id: str) -> int:
    """Return total remaining unprinted/un-dispatched copies across a submission."""

    parts = db.execute(
        "SELECT id, copies FROM print_submission_parts WHERE submission_id = ?",
        (submission_id,),
    ).fetchall()
    return sum(len(remaining_copy_indices(db, str(pid), int(copies or 1))) for pid, copies in parts)


@dataclass
class PackableCopy:
    submission_id: str
    part_id: str
    copy_index: int
    slice_id: str
    filename: str
    title: str
    material: str
    color: str
    profile: str
    gcode_bytes: bytes
    duration_s: float
    filament_mm: float
    created_at: str
    priority: float = 0.0


@dataclass
class PlacedBatchItem:
    item: PackableCopy
    x_mm: float | None
    y_mm: float | None
    width_mm: float
    height_mm: float
    rotated_90: bool


@dataclass
class PackedPlateResult:
    items: list[PlacedBatchItem]
    gcode_bytes: bytes
    duration_s: float
    filament_mm: float
    merged: bool


def _colors_compatible(anchor_color: str, candidate_color: str) -> bool:
    a = anchor_color.strip().lower()
    c = candidate_color.strip().lower()
    return a == c or a == "random" or c == "random"


def _effective_plate_xy(
    model_key: str,
    bed_x_mm: float | None,
    bed_y_mm: float | None,
) -> tuple[float, float]:
    fallback = plate_for_printer(model_key)
    w = float(bed_x_mm) if (bed_x_mm is not None and float(bed_x_mm) > 0) else fallback.width
    h = float(bed_y_mm) if (bed_y_mm is not None and float(bed_y_mm) > 0) else fallback.height
    return w, h


def _is_mergeable_gcode(pg: ParsedGcode) -> bool:
    return bool(pg.relative_e and not pg.uses_absolute_e and not pg.uses_relative_xyz)


def pack_single_plate(
    candidates: list[PackableCopy],
    model_key: str,
    *,
    bed_x_mm: float | None = None,
    bed_y_mm: float | None = None,
    margin: float = 1.0,
    allow_rotation: bool = True,
) -> PackedPlateResult:
    """Pack as many compatible items as fit onto one build plate and merge G-code.

    ``candidates[0]`` is the highest-priority anchor and is always included.
    If the anchor's G-code is not parseable (e.g. minimal dummy G-code in unit
    tests), falls back to dispatching the single anchor item verbatim. If a
    parsed anchor's footprint exceeds the build plate dimensions, raises
    :class:`ValueError`.
    """

    if not candidates:
        raise ValueError("candidates must be non-empty")

    anchor = candidates[0]
    parsed_cache: dict[str, ParsedGcode | None] = {}

    def _get_parsed(item: PackableCopy) -> ParsedGcode | None:
        if item.slice_id in parsed_cache:
            return parsed_cache[item.slice_id]
        try:
            pg = parse_gcode(item.gcode_bytes.decode("utf-8"), source=item.filename)
            if pg.footprint is None:
                pg = None
        except (GcodeFormatError, UnicodeDecodeError):
            pg = None
        parsed_cache[item.slice_id] = pg
        return pg

    anchor_pg = _get_parsed(anchor)
    if anchor_pg is None:
        return PackedPlateResult(
            items=[
                PlacedBatchItem(
                    item=anchor,
                    x_mm=None,
                    y_mm=None,
                    width_mm=0.0,
                    height_mm=0.0,
                    rotated_90=False,
                )
            ],
            gcode_bytes=anchor.gcode_bytes,
            duration_s=float(anchor.duration_s or 0.0),
            filament_mm=float(anchor.filament_mm or 0.0),
            merged=False,
        )

    plate_w, plate_h = _effective_plate_xy(model_key, bed_x_mm, bed_y_mm)
    packer = PlatePacker(plate_w, plate_h, margin=margin)
    anchor_w, anchor_h = anchor_pg.footprint_size()
    anchor_placement = packer.place(
        0, Rect(w=anchor_w, h=anchor_h), allow_rotation=allow_rotation
    )
    if anchor_placement is None:
        raise ValueError(
            f"Anchor part {anchor.filename!r} ({anchor_w:.1f}x{anchor_h:.1f}mm) "
            f"exceeds build plate {plate_w:.1f}x{plate_h:.1f}mm for {model_key}"
        )

    placed_pairs: list[tuple[PackableCopy, ParsedGcode, Placement]] = [
        (anchor, anchor_pg, anchor_placement)
    ]
    anchor_mat = anchor.material.strip().lower()
    anchor_prof = anchor.profile.strip().lower()
    anchor_color = anchor.color

    if _is_mergeable_gcode(anchor_pg):
        for idx, cand in enumerate(candidates[1:], start=1):
            if (
                cand.material.strip().lower() != anchor_mat
                or cand.profile.strip().lower() != anchor_prof
                or not _colors_compatible(anchor_color, cand.color)
            ):
                continue
            cand_pg = _get_parsed(cand)
            if cand_pg is None or not _is_mergeable_gcode(cand_pg):
                continue
            try:
                _layer_grid(
                    [p.layer_heights for _, p, _ in placed_pairs] + [cand_pg.layer_heights]
                )
            except IncompatibleLayersError:
                continue
            cw, ch = cand_pg.footprint_size()
            pl = packer.place(idx, Rect(w=cw, h=ch), allow_rotation=allow_rotation)
            if pl is not None:
                placed_pairs.append((cand, cand_pg, pl))
                if (
                    anchor_color.strip().lower() == "random"
                    and cand.color.strip().lower() != "random"
                ):
                    anchor_color = cand.color

    if len(placed_pairs) == 1:
        fp = anchor_pg.footprint
        assert fp is not None
        return PackedPlateResult(
            items=[
                PlacedBatchItem(
                    item=anchor,
                    x_mm=fp[0],
                    y_mm=fp[1],
                    width_mm=anchor_w,
                    height_mm=anchor_h,
                    rotated_90=False,
                )
            ],
            gcode_bytes=anchor.gcode_bytes,
            duration_s=float(anchor.duration_s or 0.0),
            filament_mm=float(anchor.filament_mm or 0.0),
            merged=False,
        )

    placed_parts: list[PlacedPart] = []
    batch_items: list[PlacedBatchItem] = []
    name_counts: dict[str, int] = {}
    for item, pg, pl in placed_pairs:
        stem = Path(item.filename).stem or "part"
        base_name = f"{stem}_c{item.copy_index}" if item.copy_index > 0 else stem
        cnt = name_counts.get(base_name, 0) + 1
        name_counts[base_name] = cnt
        part_name = base_name if cnt == 1 else f"{base_name}_{cnt}"
        fp = pg.footprint or (0.0, 0.0, 0.0, 0.0)
        placed_parts.append(
            PlacedPart(
                index=len(placed_parts),
                name=part_name,
                parsed=pg,
                dx=pl.x - fp[0],
                dy=pl.y - fp[1],
                rotated=pl.rotated,
            )
        )
        batch_items.append(
            PlacedBatchItem(
                item=item,
                x_mm=pl.x,
                y_mm=pl.y,
                width_mm=pl.w,
                height_mm=pl.h,
                rotated_90=pl.rotated,
            )
        )

    merged_gcode = merge_parts(placed_parts).encode("utf-8")
    total_duration = sum(float(p.item.duration_s or 0.0) for p in batch_items)
    total_filament = sum(float(p.item.filament_mm or 0.0) for p in batch_items)
    return PackedPlateResult(
        items=batch_items,
        gcode_bytes=merged_gcode,
        duration_s=total_duration,
        filament_mm=total_filament,
        merged=True,
    )
