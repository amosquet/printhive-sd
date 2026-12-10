"""Parsing and translation of per-job G-code produced by Orca Slicer.

Design D-02 (Slice-Once G-code Merging) slices each job once and caches the
result. Batching then works on the cached G-code:

1. extract the printed footprint (bounding box of extrusion paths, brim and
   skirt included) from the file,
2. split the file into a start block, per-layer blocks and an end block,
3. translate each layer's X/Y coordinates by the packed plate offset and
   interleave all parts layer by layer when merging.

The parser targets the Orca Slicer 2.5.x grammar, which wraps the machine code
in ``; EXECUTABLE_BLOCK_START`` / ``; EXECUTABLE_BLOCK_END`` and marks layers
with ``;LAYER_CHANGE`` followed by ``;Z:<height>``. Per the trade study, the
input grammar is constrained at slicing time: relative extrusion (M83), no arc
fitting (G2/G3 are rejected), uniform layer heights within a batch.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

LAYER_MARKER = ";LAYER_CHANGE"
EXEC_START = "; EXECUTABLE_BLOCK_START"
EXEC_END = "; EXECUTABLE_BLOCK_END"

_MOTION_RE = re.compile(r"^\s*G([0123])\b")
_PARAM_RE = re.compile(r"\b([XYZEFIJ])(-?\d+(?:\.\d+)?|-?\.\d+)")
_XY_PARAM_RE = re.compile(r"\b([XY])(-?\d+(?:\.\d+)?|-?\.\d+)")
_Z_COMMENT_RE = re.compile(r"^\s*;\s*Z:\s*(-?\d+(?:\.\d+)?)")
_TIME_COMMENT_RE = re.compile(r"^\s*;\s*TIME_ELAPSED:\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_ESTIMATED_TIME_RE = re.compile(r"^\s*;\s*estimated printing time[^=]*=\s*(.+?)\s*$", re.IGNORECASE)
_FILAMENT_MM_RE = re.compile(r"^\s*;\s*filament used \[mm\]\s*=\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_TIME_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(h|m|s)", re.IGNORECASE)


class GcodeFormatError(ValueError):
    """Raised when a cached G-code file violates the constrained grammar."""


@dataclass
class Layer:
    """One printed layer: its Z height and the raw (untranslated) lines."""

    z: float
    lines: list[str] = field(default_factory=list)


@dataclass
class ParsedGcode:
    """A cached per-job G-code file split into start / layers / end."""

    start_lines: list[str]
    layers: list[Layer]
    end_lines: list[str]
    footprint: tuple[float, float, float, float] | None  # min_x, min_y, max_x, max_y
    duration_s: float | None
    filament_mm: float | None
    source: str = ""
    relative_e: bool = True
    uses_relative_xyz: bool = False
    uses_absolute_e: bool = False

    @property
    def layer_heights(self) -> list[float]:
        return [layer.z for layer in self.layers]

    def footprint_size(self, margin: float = 0.0) -> tuple[float, float]:
        """Footprint width/height, optionally expanded by ``margin`` per side."""

        if self.footprint is None:
            raise GcodeFormatError(f"{self.source or 'gcode'} has no extrusion footprint")
        min_x, min_y, max_x, max_y = self.footprint
        return (max_x - min_x + 2 * margin, max_y - min_y + 2 * margin)


def _parse_params(line: str) -> dict[str, float]:
    code = line.split(";", 1)[0]
    params: dict[str, float] = {}
    for match in _PARAM_RE.finditer(code):
        params[match.group(1)] = float(match.group(2))
    return params


def parse_duration(text: str) -> float | None:
    """Parse an Orca ``; estimated printing time = 1h 2m 3s`` comment."""

    seconds = 0.0
    found = False
    for part in _TIME_PART_RE.finditer(text):
        value = float(part.group(1))
        unit = part.group(2).lower()
        if unit == "h":
            seconds += value * 3600
        elif unit == "m":
            seconds += value * 60
        else:
            seconds += value
        found = True
    return seconds if found else None


def _scan_footprint_and_mode(
    lines: list[str],
    initial_lines: list[str] | None = None,
) -> tuple[tuple[float, float, float, float] | None, bool, bool, bool]:
    """Find the extrusion footprint and track positioning modes in the body."""

    min_x = min_y = float("inf")
    max_x = max_y = float("-inf")
    found = False
    relative_e = True  # Orca profiles use M83; refined while scanning
    relative_xyz = False
    uses_relative_xyz = False
    uses_absolute_e = False
    last_abs_e = 0.0

    for line in initial_lines or ():
        code = line.split(";", 1)[0].strip()
        if code == "M83":
            relative_e = True
        elif code == "M82":
            relative_e = False
        elif code == "G90":
            relative_xyz = False
        elif code == "G91":
            relative_xyz = True
        elif code.startswith("G92"):
            g92_params = _parse_params(code)
            if "E" in g92_params:
                last_abs_e = g92_params["E"]

    cur_x: float | None = None
    cur_y: float | None = None
    for line in lines:
        code = line.split(";", 1)[0].strip()
        if code == "M83":
            relative_e = True
            continue
        if code == "M82":
            relative_e = False
            uses_absolute_e = True
            continue
        if code == "G90":
            relative_xyz = False
            continue
        if code == "G91":
            relative_xyz = True
            continue
        if code.startswith("G92"):
            g92_params = _parse_params(code)
            if "E" in g92_params:
                last_abs_e = g92_params["E"]
            continue
        if not _MOTION_RE.match(line):
            continue
        if relative_xyz:
            uses_relative_xyz = True
        params = _parse_params(line)
        prev_x, prev_y = cur_x, cur_y
        if "X" in params:
            cur_x = (cur_x or 0.0) + params["X"] if relative_xyz else params["X"]
        if "Y" in params:
            cur_y = (cur_y or 0.0) + params["Y"] if relative_xyz else params["Y"]
        if "E" not in params:
            continue
        if relative_e:
            extruding = params["E"] > 0
        else:
            uses_absolute_e = True
            extruding = params["E"] > last_abs_e
            last_abs_e = params["E"]
        if not extruding or ("X" not in params and "Y" not in params):
            continue
        for px in (prev_x, cur_x):
            if px is not None:
                min_x = min(min_x, px)
                max_x = max(max_x, px)
                found = True
        for py in (prev_y, cur_y):
            if py is not None:
                min_y = min(min_y, py)
                max_y = max(max_y, py)
                found = True
    if not found or min_x == float("inf") or min_y == float("inf"):
        return None, relative_e, uses_relative_xyz, uses_absolute_e
    return (min_x, min_y, max_x, max_y), relative_e, uses_relative_xyz, uses_absolute_e


def parse_gcode(text: str, source: str = "") -> ParsedGcode:
    """Parse a cached per-job G-code file into start block, layers and end block."""

    lines = text.splitlines()

    exec_start = next((i for i, ln in enumerate(lines) if ln.strip() == EXEC_START), None)
    exec_end = next((i for i, ln in enumerate(lines) if ln.strip() == EXEC_END), None)
    region_start = exec_start + 1 if exec_start is not None else 0
    region_end = exec_end if exec_end is not None else len(lines)

    region = lines[region_start:region_end]
    first_layer = next((i for i, ln in enumerate(region) if ln.strip() == LAYER_MARKER), None)
    if first_layer is None:
        raise GcodeFormatError(
            f"{source or 'gcode'}: no {LAYER_MARKER} marker; not a sliced job file"
        )

    start_lines = [ln for ln in region[:first_layer] if ln.strip()]

    body = region[first_layer:]
    # If Orca marks the machine end G-code with ;TYPE:Custom after the last
    # ;LAYER_CHANGE, cut there (plus any immediately preceding M106 S0) so that
    # park/retract moves in machine_end_gcode stay in end_lines. Otherwise fall
    # back to cutting after the last XY/E motion line.
    last_layer_idx = max(i for i, ln in enumerate(body) if ln.strip() == LAYER_MARKER)
    custom_end = next(
        (i for i in range(last_layer_idx + 1, len(body)) if body[i].strip() == ";TYPE:Custom"),
        None,
    )
    if custom_end is not None:
        end_start = custom_end
        while end_start > last_layer_idx:
            prev_ln = body[end_start - 1].strip()
            cmd = prev_ln.split(";", 1)[0].strip()
            is_fan_off = cmd == "M107" or bool(re.match(r"^M106\b.*\bS0(?:\.0*)?\b", cmd))
            is_benign_comment = prev_ln.startswith(";") and not (
                prev_ln == LAYER_MARKER or prev_ln.startswith((";Z:", "; stop printing"))
            )
            if prev_ln == "" or is_fan_off or is_benign_comment:
                end_start -= 1
            else:
                break
    else:
        last_motion = -1
        for i, ln in enumerate(body):
            if _MOTION_RE.match(ln) and _parse_params(ln) and any(
                axis in _parse_params(ln) for axis in ("X", "Y", "E")
            ):
                last_motion = i
        if last_motion < 0:
            raise GcodeFormatError(f"{source or 'gcode'}: no motion commands in body")
        end_start = last_motion + 1
    end_lines = [ln for ln in body[end_start:] if ln.strip()]
    body = body[:end_start]
    if not any(_MOTION_RE.match(ln) for ln in body):
        raise GcodeFormatError(f"{source or 'gcode'}: no motion commands in body")

    # Split the body into layer chunks on each ;LAYER_CHANGE marker.
    chunks: list[list[str]] = []
    current: list[str] = []
    for ln in body:
        if ln.strip() == LAYER_MARKER:
            if current:
                chunks.append(current)
            current = [ln]
        else:
            current.append(ln)
    if current:
        chunks.append(current)

    # Orca emits the marker once from the layer-change G-code template and once
    # from the slicer itself, so consecutive chunks with the same Z are one layer.
    layers: list[Layer] = []
    for chunk in chunks:
        z: float | None = None
        for ln in chunk:
            m = _Z_COMMENT_RE.match(ln)
            if m:
                z = float(m.group(1))
                break
        if z is None:
            z = layers[-1].z if layers else 0.0
        if layers and abs(layers[-1].z - z) < 1e-6:
            layers[-1].lines.extend(chunk)
        else:
            layers.append(Layer(z=z, lines=chunk))

    # Orca emits next-layer fan changes (M106) right after `; stop printing object`
    # at the tail of the previous layer, immediately before `;LAYER_CHANGE`. Move
    # those trailing M106 commands into the next layer so they do not affect other
    # parts still printing the current layer (especially Layer 0 bed adhesion).
    for idx in range(len(layers) - 1):
        cur_lines = layers[idx].lines
        last_mot = max(
            (i for i, ln in enumerate(cur_lines) if _MOTION_RE.match(ln)),
            default=-1,
        )
        if last_mot < 0:
            continue
        kept = cur_lines[: last_mot + 1]
        carry_m106: list[str] = []
        for ln in cur_lines[last_mot + 1 :]:
            cmd = ln.split(";", 1)[0].strip()
            if cmd.startswith(("M106", "M107")):
                carry_m106.append(ln)
            else:
                kept.append(ln)
        if carry_m106:
            layers[idx].lines = kept
            next_lines = layers[idx + 1].lines
            insert_at = next(
                (i for i, ln in enumerate(next_lines) if _MOTION_RE.match(ln)),
                len(next_lines),
            )
            layers[idx + 1].lines = (
                next_lines[:insert_at] + carry_m106 + next_lines[insert_at:]
            )

    footprint, relative_e, uses_relative_xyz, uses_absolute_e = _scan_footprint_and_mode(
        body, initial_lines=start_lines
    )

    duration_s: float | None = None
    for ln in lines:
        m = _ESTIMATED_TIME_RE.match(ln)
        if m:
            duration_s = parse_duration(m.group(1))
            break
    if duration_s is None:
        elapsed = [float(m.group(1)) for ln in lines if (m := _TIME_COMMENT_RE.match(ln))]
        if elapsed:
            duration_s = elapsed[-1]

    filament_mm: float | None = None
    for ln in lines:
        m = _FILAMENT_MM_RE.match(ln)
        if m:
            filament_mm = float(m.group(1))
            break

    return ParsedGcode(
        start_lines=start_lines,
        layers=layers,
        end_lines=end_lines,
        footprint=footprint,
        duration_s=duration_s,
        filament_mm=filament_mm,
        source=source,
        relative_e=relative_e,
        uses_absolute_e=uses_absolute_e,
        uses_relative_xyz=uses_relative_xyz,
    )


def _fmt_coord(value: float) -> str:
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    if text in ("", "-", "-0"):
        return "0"
    return text


def translate_xy(
    line: str,
    dx: float,
    dy: float,
    *,
    rotated: bool = False,
    footprint: tuple[float, float, float, float] | None = None,
) -> str:
    """Translate (and optionally 90-degree CCW rotate) X/Y of a G0/G1 line.

    When ``rotated`` is True, coordinates are rotated 90 degrees CCW within
    ``footprint`` ``(min_x, min_y, max_x, max_y)`` before applying ``(dx, dy)``:
    ``x' = min_x + (max_y - y) + dx``, ``y' = min_y + (x - min_x) + dy``.
    Z, E, F and all non-motion commands are left untouched; G2/G3 arcs are not
    part of the constrained grammar and raise :class:`GcodeFormatError`.
    """

    if re.match(r"^\s*G[23]\b", line):
        raise GcodeFormatError(f"arc command not allowed in constrained grammar: {line!r}")
    if not re.match(r"^\s*G[01]\b", line):
        return line

    code, sep, comment = line.partition(";")

    if not rotated:
        def repl(match: re.Match[str]) -> str:
            axis = match.group(1)
            value = float(match.group(2)) + (dx if axis == "X" else dy)
            return f"{axis}{_fmt_coord(value)}"

        new_code = _XY_PARAM_RE.sub(repl, code)
        return f"{new_code}{sep}{comment}" if sep else new_code

    min_x, min_y, _max_x, max_y = footprint or (0.0, 0.0, 0.0, 0.0)
    params = _parse_params(code)
    has_x = "X" in params
    has_y = "Y" in params
    if not has_x and not has_y:
        return line

    new_x = min_x + (max_y - params["Y"]) + dx if has_y else None
    new_y = min_y + (params["X"] - min_x) + dy if has_x else None

    def repl_rot(match: re.Match[str]) -> str:
        axis = match.group(1)
        if has_x and has_y:
            return f"X{_fmt_coord(new_x)}" if axis == "X" else f"Y{_fmt_coord(new_y)}"  # type: ignore[arg-type]
        if axis == "X":
            return f"Y{_fmt_coord(new_y)}"  # type: ignore[arg-type]
        return f"X{_fmt_coord(new_x)}"  # type: ignore[arg-type]

    new_code = _XY_PARAM_RE.sub(repl_rot, code)
    return f"{new_code}{sep}{comment}" if sep else new_code


def translate_layer(
    layer: Layer,
    dx: float,
    dy: float,
    *,
    rotated: bool = False,
    footprint: tuple[float, float, float, float] | None = None,
) -> list[str]:
    """Return the layer's lines with X/Y translated (and optionally rotated)."""

    return [
        translate_xy(ln, dx, dy, rotated=rotated, footprint=footprint)
        for ln in layer.lines
    ]


def first_xy_index(lines: list[str]) -> int | None:
    """Index of the first motion line with an X or Y coordinate, if any."""

    for idx, ln in enumerate(lines):
        if _MOTION_RE.match(ln):
            params = _parse_params(ln)
            if "X" in params or "Y" in params:
                return idx
    return None


def first_xy_axes(lines: list[str]) -> tuple[float | None, float | None] | None:
    """First X and Y coordinates seen in motion lines, without fabricating 0.0."""

    idx = first_xy_index(lines)
    if idx is None:
        return None
    x: float | None = None
    y: float | None = None
    for ln in lines[idx:]:
        if _MOTION_RE.match(ln):
            params = _parse_params(ln)
            if x is None and "X" in params:
                x = params["X"]
            if y is None and "Y" in params:
                y = params["Y"]
            if x is not None and y is not None:
                break
    return (x, y)


def first_xy(lines: list[str]) -> tuple[float, float] | None:
    """First X/Y target of a (already translated) line list, if both axes are present."""

    axes = first_xy_axes(lines)
    if axes is None or axes[0] is None or axes[1] is None:
        return None
    return (axes[0], axes[1])
