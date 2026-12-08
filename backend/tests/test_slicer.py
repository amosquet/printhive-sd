"""Unit tests for Orca Slicer CLI invocation and working_dir path resolution."""

from __future__ import annotations

import subprocess
from pathlib import Path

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
