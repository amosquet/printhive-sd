"""Unit tests for Orca Slicer CLI invocation and working_dir path resolution."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from backend.batching import slicer


def test_slice_stl_resolves_relative_paths_with_working_dir(tmp_path, monkeypatch):
    caller_dir = tmp_path / "caller"
    caller_dir.mkdir()
    monkeypatch.chdir(caller_dir)

    binary = caller_dir / "bin" / "orca"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\n")

    stl_path = caller_dir / "model.stl"
    stl_path.write_text("solid test\nendsolid test\n")

    datadir = caller_dir / "profiles"
    datadir.mkdir()
    machine = datadir / "machine.json"
    process = datadir / "process.json"
    machine.write_text("{}")
    process.write_text("{}")

    workdir = tmp_path / "isolated"
    workdir.mkdir()

    calls: list[tuple[list[str], Path | None]] = []

    def fake_run(cmd, *, capture_output, text, timeout, check, cwd=None):
        calls.append((list(cmd), cwd))
        out_dir = Path(cmd[cmd.index("--outputdir") + 1])
        (out_dir / "plate_1.gcode").write_text("; ok\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    produced = slicer.slice_stl(
        Path("model.stl"),
        Path("out"),
        binary=str(Path("bin/orca")),
        datadir=Path("profiles"),
        settings="profiles/machine.json;profiles/process.json",
        working_dir=workdir,
    )

    assert produced == (caller_dir / "out" / "plate_1.gcode").resolve()
    assert len(calls) == 1
    cmd, cwd = calls[0]
    assert cwd == workdir
    assert cmd[0] == str(binary.resolve())
    assert cmd[cmd.index("--outputdir") + 1] == str((caller_dir / "out").resolve())
    assert cmd[cmd.index("--datadir") + 1] == str(datadir.resolve())
    assert cmd[cmd.index("--load-settings") + 1] == (
        f"{machine.resolve()};{process.resolve()}"
    )
    assert cmd[-1] == str(stl_path.resolve())


def test_slice_stl_rotates_on_exit_206_with_working_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("PRINTHIVE_ORCA_DATADIR", raising=False)
    monkeypatch.delenv("PRINTHIVE_ORCA_SETTINGS", raising=False)
    caller_dir = tmp_path / "caller"
    caller_dir.mkdir()
    monkeypatch.chdir(caller_dir)

    stl_path = caller_dir / "model.stl"
    stl_path.write_text("solid test\nendsolid test\n")
    workdir = tmp_path / "isolated"
    workdir.mkdir()

    calls: list[tuple[list[str], Path | None]] = []

    def fake_run(cmd, *, capture_output, text, timeout, check, cwd=None):
        calls.append((list(cmd), cwd))
        if len(calls) == 1:
            return subprocess.CompletedProcess(cmd, 206, stdout="", stderr="needs rotation")
        out_dir = Path(cmd[cmd.index("--outputdir") + 1])
        (out_dir / "plate_1.gcode").write_text("; rotated\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    produced = slicer.slice_stl(
        Path("model.stl"),
        Path("out"),
        binary="orca-slicer",
        datadir="",
        settings="",
        working_dir=workdir,
    )

    assert produced == (caller_dir / "out" / "plate_1.gcode").resolve()
    assert len(calls) == 2
    first_cmd, first_cwd = calls[0]
    second_cmd, second_cwd = calls[1]
    assert first_cwd == workdir
    assert second_cwd == workdir
    assert first_cmd[0] == "orca-slicer"
    assert second_cmd[0] == "orca-slicer"
    assert "--allow-rotations" in first_cmd
    assert second_cmd[1:3] == ["--rotate", "90"]
    assert second_cmd[second_cmd.index("--outputdir") + 1] == str(
        (caller_dir / "out").resolve()
    )
    assert second_cmd[-1] == str(stl_path.resolve())


def test_slice_stl_loads_filament_preset_for_material(tmp_path, monkeypatch):
    stl_path = tmp_path / "model.stl"
    stl_path.write_text("solid test\nendsolid test\n")
    calls: list[list[str]] = []

    def fake_run(cmd, *, capture_output, text, timeout, check, cwd=None):
        calls.append(list(cmd))
        out_dir = Path(cmd[cmd.index("--outputdir") + 1])
        (out_dir / "plate_1.gcode").write_text("; ok\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    slicer.slice_stl(
        stl_path,
        tmp_path / "out",
        binary="orca-slicer",
        material="PETG",
        printer="prusa-core-one+",
    )
    assert len(calls) == 1
    cmd = calls[0]
    assert "--load-filaments" in cmd
    fil_arg = cmd[cmd.index("--load-filaments") + 1]
    assert fil_arg.endswith("petg.filament.json")


def test_bundled_profiles_default_to_hot_plate_and_pla_60c():
    profiles_dir = slicer.default_profiles_dir()
    for name in slicer.PROFILES:
        proc = json.loads((profiles_dir / f"{name}.process.json").read_text(encoding="utf-8"))
        assert proc["curr_bed_type"] == "Hot Plate"
    for filename in set(slicer.FILAMENT_PRESETS.values()):
        fil = json.loads((profiles_dir / "filaments" / filename).read_text(encoding="utf-8"))
        assert fil["bed_type"] == ["Hot Plate"]

    pla = slicer.default_filament_profile("PLA")
    assert pla["preset"] == "pla"
    assert pla["bed_type"] == "Hot Plate"
    assert pla["bed_temp_c"] == 60
    assert pla["bed_temp_initial_c"] == 60
    assert pla["nozzle_temp_c"] == 220
    assert pla["nozzle_temp_initial_c"] == 230

    base = json.loads((profiles_dir / "filaments" / "pla.filament.json").read_text(encoding="utf-8"))
    overridden = slicer.apply_filament_profile_overrides(
        base,
        {
            **pla,
            "bed_type": "Textured PEI Plate",
            "bed_temp_c": 65,
            "bed_temp_initial_c": 70,
            "nozzle_temp_c": 245,
            "nozzle_temp_initial_c": 250,
            "fan_min_speed": 40,
            "fan_max_speed": 80,
            "max_volumetric_speed": 18.5,
            "flow_ratio": 0.98,
        },
    )
    assert overridden["bed_type"] == ["Textured PEI Plate"]
    assert overridden["hot_plate_temp"] == ["65"]
    assert overridden["textured_plate_temp_initial_layer"] == ["70"]
    assert overridden["nozzle_temperature"] == ["245"]
    assert overridden["nozzle_temperature_initial_layer"] == ["250"]
    assert overridden["nozzle_temperature_range_high"] == ["250"]
    assert overridden["fan_min_speed"] == ["40"]
    assert overridden["fan_max_speed"] == ["80"]
    assert overridden["filament_max_volumetric_speed"] == ["18.5"]
    assert overridden["filament_flow_ratio"] == ["0.98"]


def test_parse_filament_profile_json_orca_prusa_and_errors():
    profiles_dir = slicer.default_profiles_dir()
    petg_raw = json.loads(
        (profiles_dir / "filaments" / "petg.filament.json").read_text(encoding="utf-8")
    )
    petg_parsed, petg_fmt = slicer.parse_filament_profile_json(petg_raw, material_name="Custom PETG")
    assert petg_fmt == "orca"
    assert petg_parsed["preset"] == "petg"
    assert petg_parsed["bed_type"] == "Hot Plate"
    assert petg_parsed["bed_temp_c"] == 85
    assert petg_parsed["nozzle_temp_c"] == 240

    orca_textured, orca_fmt = slicer.parse_filament_profile_json(
        {
            "type": "filament",
            "filament_type": ["PLA"],
            "bed_type": ["Textured PEI Plate"],
            "hot_plate_temp": ["60"],
            "textured_plate_temp": ["68"],
            "textured_plate_temp_initial_layer": ["72"],
            "nozzle_temperature": ["215"],
            "nozzle_temperature_initial_layer": ["225"],
            "fan_min_speed": ["75%"],
            "fan_max_speed": ["100%"],
            "filament_max_volumetric_speed": ["16.5"],
            "filament_flow_ratio": ["0.96"],
        }
    )
    assert orca_fmt == "orca"
    assert orca_textured["bed_type"] == "Textured PEI Plate"
    assert orca_textured["bed_temp_c"] == 68
    assert orca_textured["bed_temp_initial_c"] == 72
    assert orca_textured["fan_min_speed"] == 75
    assert orca_textured["flow_ratio"] == 0.96

    prusa_parsed, prusa_fmt = slicer.parse_filament_profile_json(
        {
            "filament_type": "ASA",
            "temperature": 265,
            "first_layer_temperature": 270,
            "bed_temperature": 105,
            "first_layer_bed_temperature": 110,
            "min_fan_speed": 10,
            "max_fan_speed": 25,
            "filament_max_volumetric_speed": 11.5,
            "extrusion_multiplier": 0.98,
        }
    )
    assert prusa_fmt == "prusa"
    assert prusa_parsed["preset"] == "asa"
    assert prusa_parsed["bed_type"] == "Hot Plate"
    assert prusa_parsed["nozzle_temp_c"] == 265
    assert prusa_parsed["nozzle_temp_initial_c"] == 270
    assert prusa_parsed["bed_temp_c"] == 105
    assert prusa_parsed["bed_temp_initial_c"] == 110
    assert prusa_parsed["fan_min_speed"] == 10
    assert prusa_parsed["fan_max_speed"] == 25
    assert prusa_parsed["max_volumetric_speed"] == 11.5
    assert prusa_parsed["flow_ratio"] == 0.98

    with pytest.raises(ValueError, match="type 'process'"):
        slicer.parse_filament_profile_json({"type": "process", "layer_height": 0.2})

    with pytest.raises(ValueError, match="No recognized"):
        slicer.parse_filament_profile_json({"unrelated": 123})
