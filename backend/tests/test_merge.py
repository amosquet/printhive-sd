"""Tests for the slice-once G-code merger (offsets, interleaving, M486)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fixture_slicer import generate_gcode

from backend.batching.gcode import GcodeFormatError, parse_gcode
from backend.batching.merge import IncompatibleLayersError, load_part, merge_parts
from backend.batching.packing import Placement, Rect, pack_rectangles


def _box_stl(path: Path, sx: float, sy: float, sz: float) -> Path:
    v = [(0, 0, 0), (sx, 0, 0), (sx, sy, 0), (0, sy, 0), (0, 0, sz), (sx, 0, sz), (sx, sy, sz), (0, sy, sz)]
    f = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4), (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
    with path.open("w") as fh:
        fh.write(f"solid {path.stem}\n")
        for a, b, c in f:
            fh.write("  facet normal 0 0 1\n    outer loop\n")
            for p in (v[a], v[b], v[c]):
                fh.write(f"      vertex {p[0]} {p[1]} {p[2]}\n")
            fh.write("    endloop\n  endfacet\n")
        fh.write(f"endsolid {path.stem}\n")
    return path


def _placed_parts(
    tmp_path: Path, sizes: list[tuple[float, float, float]], plate=(250.0, 250.0), margin=1.0
) -> tuple[list, list[Placement]]:
    """Fixture-slice box STLs, pack their footprints, return parts with plate offsets."""

    parsed = []
    rects = []
    for i, (sx, sy, sz) in enumerate(sizes):
        stl = _box_stl(tmp_path / f"part{i}.stl", sx, sy, sz)
        pg = parse_gcode(generate_gcode(stl), source=stl.name)
        parsed.append((stl, pg))
        rects.append(Rect(w=pg.footprint_size()[0], h=pg.footprint_size()[1]))
    placements = pack_rectangles(rects, plate[0], plate[1], margin=margin)
    assert placements is not None
    parts = []
    for placement in placements:
        stl, pg = parsed[placement.index]
        fp = pg.footprint
        parts.append(
            load_part(
                placement.index,
                stl.stem,
                generate_gcode(stl),
                dx=placement.x - fp[0],
                dy=placement.y - fp[1],
                rotated=placement.rotated,
            )
        )
    return parts, placements


def _translated_footprints(parts, placements) -> list[tuple[float, float, float, float]]:
    out = []
    for part, _placement in zip(parts, placements):
        min_x, min_y, max_x, max_y = part.parsed.footprint
        w, h = max_x - min_x, max_y - min_y
        if part.rotated:
            w, h = h, w
        x0, y0 = min_x + part.dx, min_y + part.dy
        out.append((x0, y0, x0 + w, y0 + h))
    return out


def test_merge_produces_single_start_and_end(tmp_path: Path) -> None:
    parts, _ = _placed_parts(tmp_path, [(20, 20, 4), (30, 10, 4)])
    merged = merge_parts(parts)
    assert merged.count("; EXECUTABLE_BLOCK_START") == 1
    assert merged.count("; EXECUTABLE_BLOCK_END") == 1
    assert merged.count("\nM83") == 1  # shared start sequence emitted once
    assert merged.count("\nM84") == 1  # shared end sequence emitted once
    assert "M486 T2" in merged


def test_merge_interleaves_layers_and_tags_objects(tmp_path: Path) -> None:
    parts, _ = _placed_parts(tmp_path, [(20, 20, 4), (30, 10, 4)])
    merged = merge_parts(parts)
    tags = re.findall(r"^M486 S(\d+)", merged, flags=re.MULTILINE)
    zs = re.findall(r"^;Z:([\d.]+)", merged, flags=re.MULTILINE)
    n_layers = len(parts[0].parsed.layers)
    assert len(tags) == 2 * n_layers
    # layer interleaving: both parts' layer 0 before any layer 1
    assert tags[:4] == ["0", "1", "0", "1"]
    assert zs[0] == zs[1] and zs[2] == zs[3] and float(zs[2]) > float(zs[0])


def test_merge_applies_offsets_and_keeps_footprints_apart(tmp_path: Path) -> None:
    parts, placements = _placed_parts(tmp_path, [(40, 40, 4), (40, 40, 4)])
    merged = merge_parts(parts)
    reparsed = parse_gcode(merged, source="merged")
    translated = _translated_footprints(parts, placements)
    assert reparsed.footprint[0] == pytest.approx(min(t[0] for t in translated), abs=1e-3)
    assert reparsed.footprint[1] == pytest.approx(min(t[1] for t in translated), abs=1e-3)
    assert reparsed.footprint[2] == pytest.approx(max(t[2] for t in translated), abs=1e-3)
    assert reparsed.footprint[3] == pytest.approx(max(t[3] for t in translated), abs=1e-3)
    for t in translated:
        assert t[0] >= -1e-6 and t[1] >= -1e-6 and t[2] <= 250 and t[3] <= 250
    for i, a in enumerate(translated):
        for b in translated[i + 1 :]:
            overlap = a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]
            assert not overlap


def test_merge_rejects_mismatched_layer_heights(tmp_path: Path) -> None:
    stl_a = _box_stl(tmp_path / "a.stl", 20, 20, 4)
    stl_b = _box_stl(tmp_path / "b.stl", 20, 20, 4)
    text_a = generate_gcode(stl_a, layer_height=0.2)
    text_b = generate_gcode(stl_b, layer_height=0.3)  # different layer grid
    parts = [load_part(0, "a", text_a, 0.0, 0.0), load_part(1, "b", text_b, 30.0, 0.0)]
    with pytest.raises(IncompatibleLayersError):
        merge_parts(parts)


def test_merge_different_layer_counts_ok_on_same_grid(tmp_path: Path) -> None:
    stl_a = _box_stl(tmp_path / "a.stl", 20, 20, 4.0)  # 20 layers @ 0.2
    stl_b = _box_stl(tmp_path / "b.stl", 20, 20, 1.0)  # 5 layers @ 0.2
    parts = [
        load_part(0, "a", generate_gcode(stl_a), 0.0, 0.0),
        load_part(1, "b", generate_gcode(stl_b), 30.0, 0.0),
    ]
    merged = merge_parts(parts)
    assert "M486 T2" in merged
    reparsed = parse_gcode(merged, source="merged")
    assert len(reparsed.layers) == 20


def test_merge_rotates_gcode_when_placement_is_rotated(tmp_path: Path) -> None:
    # 40x60 box (+ 3mm skirt -> 46x66) on a 100x50 plate only fits when rotated to 66x46
    parts, placements = _placed_parts(tmp_path, [(40, 60, 4)], plate=(100.0, 50.0), margin=0.0)
    assert placements[0].rotated
    merged = merge_parts(parts)
    reparsed = parse_gcode(merged, source="merged-rotated")
    assert reparsed.footprint == pytest.approx((0.0, 0.0, 66.0, 46.0), abs=1e-3)
    assert not any(ln.startswith("M486 S") for ln in reparsed.start_lines)


def test_per_move_toolpath_simulation_invariants(tmp_path: Path) -> None:
    # Mix parts of different sizes and heights so rotation and early-finishing parts occur
    sizes = [(40, 60, 1.2), (40, 60, 0.8), (40, 60, 1.2), (40, 60, 0.6), (30, 30, 1.0)]
    parts, placements = _placed_parts(tmp_path, sizes, plate=(250.0, 210.0), margin=1.0)
    merged = merge_parts(parts)
    bounds_by_idx = {
        part.index: b for part, b in zip(parts, _translated_footprints(parts, placements))
    }

    active_obj: int | None = None
    cur_z = 0.0
    layer_z = 0.0
    retracted = False
    extrusion_moves_checked = 0

    for raw in merged.splitlines():
        line = raw.strip()
        if line.startswith(";Z:"):
            layer_z = float(line.split(":", 1)[1])
            continue
        code = line.split(";", 1)[0].strip()
        if code.startswith("M486 S"):
            active_obj = int(code.split("S", 1)[1])
            continue
        if not re.match(r"^G[01]\b", code):
            continue
        params = {m.group(1): float(m.group(2)) for m in re.finditer(r"\b([XYZEFIJ])(-?\d+(?:\.\d+)?|-?\.\d+)", code)}
        if "Z" in params:
            cur_z = params["Z"]
        if "E" in params:
            if params["E"] < 0:
                retracted = True
            elif params["E"] > 0 and ("X" in params or "Y" in params):
                retracted = False
                assert active_obj is not None
                # Every positive XY extrusion move must occur at the nominal layer Z (not Z-hopped)
                assert cur_z == pytest.approx(layer_z, abs=1e-5)
                x, y = params["X"], params["Y"]
                x0, y0, x1, y1 = bounds_by_idx[active_obj]
                assert x0 - 1e-3 <= x <= x1 + 1e-3 and y0 - 1e-3 <= y <= y1 + 1e-3
                for other_idx, (ox0, oy0, ox1, oy1) in bounds_by_idx.items():
                    if other_idx != active_obj:
                        assert not (ox0 + 1e-3 < x < ox1 - 1e-3 and oy0 + 1e-3 < y < oy1 - 1e-3)
                extrusion_moves_checked += 1
        if "; travel to " in line:
            assert "E" not in params
            assert retracted, f"inter-part travel move occurred without prior retraction: {line}"

    assert extrusion_moves_checked > 100


def test_merge_selects_tallest_end_lines_and_strips_orca_m486_and_m73() -> None:
    short_gcode = (
        "M83\nM555 X10 Y10 W10 H10\nM486 T1\nM486 Ashort.stl\n"
        ";LAYER_CHANGE\n;Z:0.2\nG92 E0\nM486 S0\nM73 P50 R1\n"
        "G1 X10 Y10 F1500\nG1 X20 Y20 E0.5\n"
        ";TYPE:Custom\nG1 Z1.2 F720\nM84\n"
    )
    tall_gcode = (
        "M83\nM555 X10 Y10 W10 H10\n"
        ";LAYER_CHANGE\n;Z:0.2\nG92 E0\nM486 S0\nM73 P25 R4\n"
        "G1 X10 Y10 F1200\nG1 X20 Y20 E0.5\n"
        ";LAYER_CHANGE\n;Z:50.0\nG92 E0\nG1 Z50.0\nG1 X10 Y10\nG1 X20 Y20 E0.5\n"
        ";TYPE:Custom\nG1 Z51.0 F720\nM84\n"
    )
    p_short = load_part(0, "short", short_gcode, dx=0.0, dy=0.0)
    p_tall = load_part(1, "tall", tall_gcode, dx=50.0, dy=0.0)
    merged = merge_parts([p_short, p_tall])
    lines = [ln.strip() for ln in merged.splitlines()]
    assert "G1 Z51.0 F720" in lines
    assert "G1 Z1.2 F720" not in lines
    assert "M486 S0" not in lines  # stripped Orca S0; only M486 S0 ; short / M486 S1 ; tall remain
    assert any(ln == "M486 S0 ; short" for ln in lines)
    assert any(ln == "M486 S1 ; tall" for ln in lines)
    assert not any(ln.startswith("M73 ") for ln in lines)
    assert any(ln.startswith("M555 X10.000 Y10.000 W60.000 H10.000") for ln in lines)


def test_merge_rejects_m82_and_g91_and_preserves_modal_feedrate() -> None:

    m82_gcode = "M82\n;LAYER_CHANGE\n;Z:0.2\nG1 X10 Y10 E1.0\nM84\n"
    with pytest.raises(GcodeFormatError, match="M82"):
        merge_parts([load_part(0, "m82", m82_gcode, dx=0.0, dy=0.0)])

    g91_gcode = "M83\n;LAYER_CHANGE\n;Z:0.2\nG91\nG1 X10 Y10 E0.5\nG90\nM84\n"
    with pytest.raises(GcodeFormatError, match="G91"):
        merge_parts([load_part(0, "g91", g91_gcode, dx=0.0, dy=0.0)])

    part_a = (
        "M83\n;LAYER_CHANGE\n;Z:0.2\nG92 E0\nG1 Z0.2 F1800\nG1 X10 Y10\nG1 X20 Y10 E0.5 F1200\n"
        ";LAYER_CHANGE\n;Z:0.4\nG92 E0\nG1 Z0.4\nG1 X10 Y10\nG1 X20 Y10 E0.5\nM84\n"
    )
    part_b = (
        "M83\n;LAYER_CHANGE\n;Z:0.2\nG92 E0\nG1 Z0.2 F1800\nG1 X10 Y10\nG1 X20 Y10 E0.5 F900\n"
        ";LAYER_CHANGE\n;Z:0.4\nG92 E0\nG1 Z0.4\nG1 X10 Y10\nG1 X20 Y10 E0.5\nM84\n"
    )
    merged = merge_parts([load_part(0, "a", part_a, 0.0, 0.0), load_part(1, "b", part_b, 40.0, 0.0)])
    assert "G1 F900 ; restore feedrate" in merged
    assert "G1 E-0.8 F2400 ; retract before part switch" in merged
    assert "G1 E0.8 F2400 ; unretract after part switch" in merged



@pytest.mark.parametrize(
    "start,body",
    [
        ("M83", "M82\nM83\nG1 X20 Y20 E0.5"),
        ("M82", "G1 X20 Y20 E1.0\nM83\nG1 X25 Y20 E0.5"),
    ],
)
def test_merge_rejects_absolute_extrusion_even_when_body_ends_in_relative_mode(start, body):
    gcode = f"{start}\n;LAYER_CHANGE\n;Z:0.2\nG1 X10 Y10\n{body}\nM84\n"
    part = load_part(0, "mixed-mode", gcode, 0.0, 0.0)
    assert part.parsed.relative_e
    assert part.parsed.uses_absolute_e
    with pytest.raises(GcodeFormatError, match="M82"):
        merge_parts([part])


def test_merge_tags_setup_and_travels_before_lowering_at_object_switch():
    def source(prefix):
        return (
            "M83\n;LAYER_CHANGE\n;Z:0.2\n" + prefix
            + "G1 X10 Y10\nG1 X20 Y20 E0.5\nM104 S0\nM84\n"
        )

    first = load_part(0, "first", source("G1 Z0.2\n"), 0.0, 0.0)
    second = load_part(1, "second", source("M106 S128\nG1 Z0.6\nG1 Z0.2\n"), 40.0, 0.0)
    merged = merge_parts([first, second])
    switched = merged[merged.index("M486 S1 ; second"):]
    ordered = [
        "M486 S1 ; second",
        "M106 S128",
        "G1 E-0.8 F2400",
        "G1 Z0.6",
        "; travel to second",
        "G1 Z0.2",
        "G1 E0.8 F2400",
        "M486 S-1 ; end printable objects\nM104 S0",
    ]
    positions = [switched.index(line) for line in ordered]
    assert positions == sorted(positions)


def test_single_print_clearance_coordinates_match_untranslated_gcode():
    from backend.copy_tracking import PackableCopy, pack_single_plate

    gcode = b"M83\n;LAYER_CHANGE\n;Z:0.2\nG1 X32 Y46\nG1 X42 Y56 E0.5\nM84\n"
    item = PackableCopy(
        submission_id="submission",
        part_id="part",
        copy_index=0,
        slice_id="slice",
        filename="part.stl",
        title="Part",
        material="PLA",
        color="black",
        profile="standard",
        gcode_bytes=gcode,
        duration_s=10,
        filament_mm=1,
        created_at="",
    )
    plate = pack_single_plate([item], "prusa-core-one+")
    assert not plate.merged
    assert plate.gcode_bytes == gcode
    assert (plate.items[0].x_mm, plate.items[0].y_mm) == (32, 46)


def test_merge_restores_feedrate_after_same_part_travel_move() -> None:
    part_tall = (
        "M83\n"
        ";LAYER_CHANGE\n;Z:0.2\nG92 E0\nG1 Z0.2 F1800\nG1 X10 Y10\nG1 X20 Y10 E0.5 F1200\n"
        ";LAYER_CHANGE\n;Z:0.4\nG92 E0\nG1 Z0.4\nG1 X10 Y10\nG1 X20 Y10 E0.5\n"
        ";LAYER_CHANGE\n;Z:0.6\nG92 E0\nG1 Z0.6\nG1 X10 Y10\nG1 X20 Y10 E0.5\n"
        "M84\n"
    )
    part_short = (
        "M83\n"
        ";LAYER_CHANGE\n;Z:0.2\nG92 E0\nG1 Z0.2 F1800\nG1 X10 Y10\nG1 X20 Y10 E0.5 F900\n"
        "M84\n"
    )
    merged = merge_parts(
        [load_part(0, "tall", part_tall, 0.0, 0.0), load_part(1, "short", part_short, 40.0, 0.0)]
    )
    # On layer Z:0.6, only "tall" remains (same-part branch); after "; travel to tall",
    # the feedrate must be restored to F1200 before the F-less moves run.
    z06_section = merged[merged.index(";Z:0.6"):]
    travel_idx = z06_section.index("; travel to tall")
    restore_idx = z06_section.index("G1 F1200 ; restore feedrate")
    extrude_match = re.search(r"G1 X20(?:\.0+)? Y10(?:\.0+)? E0\.5", z06_section)
    assert extrude_match is not None
    assert travel_idx < restore_idx < extrude_match.start()


def test_pack_single_plate_random_anchor_color_not_locked_by_failed_candidate() -> None:
    from backend.copy_tracking import PackableCopy, pack_single_plate

    small_gcode = b"M83\n;LAYER_CHANGE\n;Z:0.2\nG1 X10 Y10 F1200\nG1 X30 Y30 E0.5\nM84\n"
    # Too big to fit alongside anchor on a 100x100 bed
    huge_gcode = b"M83\n;LAYER_CHANGE\n;Z:0.2\nG1 X0 Y0 F1200\nG1 X95 Y95 E0.5\nM84\n"

    anchor = PackableCopy(
        submission_id="s0",
        part_id="p0",
        copy_index=0,
        slice_id="sl0",
        filename="anchor.stl",
        title="Anchor",
        material="PLA",
        color="random",
        profile="standard",
        gcode_bytes=small_gcode,
        duration_s=100,
        filament_mm=10,
        created_at="2026-01-01T00:00:00Z",
    )
    red_too_big = PackableCopy(
        submission_id="s1",
        part_id="p1",
        copy_index=0,
        slice_id="sl1",
        filename="red.stl",
        title="Red",
        material="PLA",
        color="red",
        profile="standard",
        gcode_bytes=huge_gcode,
        duration_s=100,
        filament_mm=10,
        created_at="2026-01-01T00:01:00Z",
    )
    blue_fits = PackableCopy(
        submission_id="s2",
        part_id="p2",
        copy_index=0,
        slice_id="sl2",
        filename="blue.stl",
        title="Blue",
        material="PLA",
        color="blue",
        profile="standard",
        gcode_bytes=small_gcode,
        duration_s=100,
        filament_mm=10,
        created_at="2026-01-01T00:02:00Z",
    )

    plate = pack_single_plate(
        [anchor, red_too_big, blue_fits],
        "prusa-core-one+",
        bed_x_mm=100.0,
        bed_y_mm=100.0,
    )
    assert [it.item.part_id for it in plate.items] == ["p0", "p2"]
    assert plate.merged is True


def test_pack_single_plate_checks_transitive_layer_grid_and_mergeability() -> None:
    from backend.copy_tracking import PackableCopy, pack_single_plate

    anchor_short = (
        b"M83\n"
        b";LAYER_CHANGE\n;Z:0.2\nG1 X10 Y10 F1200\nG1 X20 Y20 E0.5\n"
        b";LAYER_CHANGE\n;Z:0.4\nG1 X10 Y10\nG1 X20 Y20 E0.5\nM84\n"
    )
    tall_02 = (
        b"M83\n"
        b";LAYER_CHANGE\n;Z:0.2\nG1 X10 Y10 F1200\nG1 X20 Y20 E0.5\n"
        b";LAYER_CHANGE\n;Z:0.4\nG1 X10 Y10\nG1 X20 Y20 E0.5\n"
        b";LAYER_CHANGE\n;Z:0.6\nG1 X10 Y10\nG1 X20 Y20 E0.5\nM84\n"
    )
    tall_divergent = (
        b"M83\n"
        b";LAYER_CHANGE\n;Z:0.2\nG1 X10 Y10 F1200\nG1 X20 Y20 E0.5\n"
        b";LAYER_CHANGE\n;Z:0.4\nG1 X10 Y10\nG1 X20 Y20 E0.5\n"
        b";LAYER_CHANGE\n;Z:0.7\nG1 X10 Y10\nG1 X20 Y20 E0.5\nM84\n"
    )
    m82_cand = b"M82\n;LAYER_CHANGE\n;Z:0.2\nG1 X10 Y10\nG1 X20 Y20 E0.5\nM84\n"

    def _mk(pid: str, gcode: bytes) -> PackableCopy:
        return PackableCopy(
            submission_id=pid,
            part_id=pid,
            copy_index=0,
            slice_id=f"sl-{pid}",
            filename=f"{pid}.stl",
            title=pid,
            material="PLA",
            color="black",
            profile="standard",
            gcode_bytes=gcode,
            duration_s=60,
            filament_mm=5,
            created_at="2026-01-01T00:00:00Z",
        )

    plate = pack_single_plate(
        [_mk("a", anchor_short), _mk("b", tall_02), _mk("c", tall_divergent), _mk("d", m82_cand)],
        "prusa-core-one+",
    )
    assert [it.item.part_id for it in plate.items] == ["a", "b"]
    assert plate.merged is True


def test_pack_single_plate_raises_on_oversized_anchor() -> None:
    from backend.copy_tracking import PackableCopy, pack_single_plate

    oversized_gcode = b"M83\n;LAYER_CHANGE\n;Z:0.2\nG1 X0 Y0 F1200\nG1 X300 Y300 E0.5\nM84\n"
    anchor = PackableCopy(
        submission_id="s0",
        part_id="p0",
        copy_index=0,
        slice_id="sl0",
        filename="huge.stl",
        title="Huge",
        material="PLA",
        color="black",
        profile="standard",
        gcode_bytes=oversized_gcode,
        duration_s=100,
        filament_mm=10,
        created_at="2026-01-01T00:00:00Z",
    )
    with pytest.raises(ValueError, match="exceeds build plate"):
        pack_single_plate([anchor], "prusa-core-one+", bed_x_mm=250.0, bed_y_mm=220.0)
