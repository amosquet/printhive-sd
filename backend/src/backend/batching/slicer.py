"""Orca Slicer CLI wrapper (SYS-04, SYS-11).

Every job is sliced exactly once at submission time and the resulting G-code
is cached; the batching stage (:mod:`backend.batching.pipeline`) never
re-slices. The binary is located via, in order:

1. the ``PRINTHIVE_ORCA_SLICER`` environment variable,
2. ``orca-slicer`` / ``OrcaSlicer`` on ``PATH``,
3. the macOS app bundle ``/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer``.

Profiles are pinned per the trade study: pass a ``--load-settings`` file and
optionally a ``--datadir`` with the team's preset bundle via
:func:`slice_stl`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

DEFAULT_MACOS_BUNDLE = Path("/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer")

# FR-05 profiles pinned in the repo: backend/profiles/<profile>.process.json
PROFILES = ("draft", "standard", "high_strength")
MACHINE_PRESET = "printhive_mk4.machine.json"
MACHINE_PRESETS: dict[str, str] = {
    "prusa-mk4": "printhive_mk4.machine.json",
    "prusa-core-one": "printhive_core_one_plus.machine.json",
    "prusa-core-one+": "printhive_core_one_plus.machine.json",
    "prusa-core-one-plus": "printhive_core_one_plus.machine.json",
    "bambu-x1c": "printhive_bambu_x1c.machine.json",
    "bambu-p1s": "printhive_bambu_x1c.machine.json",
    "bambu-h2d": "printhive_h2d_pro.machine.json",
    "bambu-h2d-pro": "printhive_h2d_pro.machine.json",
}
FILAMENT_PRESETS: dict[str, str] = {
    "pla": "pla.filament.json",
    "petg": "petg.filament.json",
    "abs": "abs.filament.json",
    "asa": "asa.filament.json",
    "tpu": "tpu.filament.json",
    "flex": "tpu.filament.json",
}
VALID_BED_TYPES: tuple[str, ...] = (
    "Hot Plate",
    "Cool Plate",
    "Textured PEI Plate",
    "Engineering Plate",
)
BED_TYPE_TEMP_KEYS: dict[str, tuple[str, str]] = {
    "Hot Plate": ("hot_plate_temp", "hot_plate_temp_initial_layer"),
    "Cool Plate": ("cool_plate_temp", "cool_plate_temp_initial_layer"),
    "Textured PEI Plate": ("textured_plate_temp", "textured_plate_temp_initial_layer"),
    "Engineering Plate": ("eng_plate_temp", "eng_plate_temp_initial_layer"),
}
BED_TYPE_ALIASES: dict[str, str] = {
    "hot plate": "Hot Plate",
    "high temp plate": "Hot Plate",
    "smooth pei plate": "Hot Plate",
    "smooth pei": "Hot Plate",
    "cool plate": "Cool Plate",
    "cool plate supertack": "Cool Plate",
    "textured pei plate": "Textured PEI Plate",
    "textured plate": "Textured PEI Plate",
    "engineering plate": "Engineering Plate",
}


def normalize_printer_name(printer: str) -> str:
    """Canonical printer key (e.g. 'Prusa Core One+' -> 'prusa-core-one+')."""

    key = "-".join(printer.strip().lower().replace("_", "-").split())
    if key.startswith("bambu-lab-"):
        key = "bambu-" + key.removeprefix("bambu-lab-")
    return key


def machine_preset_for_printer(printer: str = "prusa-mk4") -> str:
    """Machine preset filename in ``backend/profiles/`` for ``printer``."""

    key = normalize_printer_name(printer)
    return MACHINE_PRESETS.get(key, MACHINE_PRESET)


def default_profiles_dir() -> Path:
    """The pinned Orca preset bundle committed at backend/profiles/."""

    return Path(__file__).resolve().parents[3] / "profiles"


def normalize_filament_preset_key(preset_or_material: str = "PLA") -> str:
    """Return the canonical key in ``FILAMENT_PRESETS`` (defaulting to ``pla``)."""

    key = (preset_or_material or "pla").strip().lower()
    if key == "flex":
        return "tpu"
    if key in FILAMENT_PRESETS:
        return key
    return "pla"


def filament_preset_for_material(
    material: str = "PLA",
    preset: str | None = None,
) -> Path:
    """Resolved filament preset path under ``backend/profiles/filaments/``."""

    key = (preset or material).strip().lower()
    filename = FILAMENT_PRESETS.get(key, FILAMENT_PRESETS["pla"])
    return default_profiles_dir() / "filaments" / filename


def _first_str(data: dict[str, Any], key: str) -> str | None:
    raw = data.get(key)
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if raw is None:
        return None
    text = str(raw).strip()
    return text if text and text.lower() != "nil" else None


def _first_num(data: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        text = _first_str(data, key)
        if text is None:
            continue
        cleaned = text[:-1].strip() if text.endswith("%") else text
        try:
            return float(cleaned)
        except ValueError:
            continue
    return None


def _preset_num(data: dict[str, Any], key: str, fallback: float) -> float:
    parsed = _first_num(data, key)
    return parsed if parsed is not None else fallback


def _infer_preset_key(data: dict[str, Any], material_name: str) -> str:
    explicit = _first_str(data, "preset")
    if explicit and explicit.lower() in FILAMENT_PRESETS:
        return normalize_filament_preset_key(explicit)
    hints = [
        _first_str(data, "filament_type") or "",
        _first_str(data, "name") or "",
        _first_str(data, "filament_settings_id") or "",
        _first_str(data, "inherits") or "",
        material_name or "",
    ]
    combined = " ".join(hints).lower()
    for token, preset_key in (
        ("petg", "petg"),
        ("asa", "asa"),
        ("abs", "abs"),
        ("tpu", "tpu"),
        ("flex", "tpu"),
        ("pla", "pla"),
    ):
        if token in combined:
            return preset_key
    return normalize_filament_preset_key(material_name)


def parse_filament_profile_json(
    raw: dict[str, Any],
    *,
    material_name: str = "PLA",
) -> tuple[dict[str, Any], str]:
    """Parse an OrcaSlicer, PrusaSlicer, or PrintHive JSON filament preset.

    Returns ``(normalized_profile, source_format)`` where ``source_format`` is
    ``"orca"``, ``"prusa"``, or ``"printhive"``.
    """

    if not isinstance(raw, dict):
        raise TypeError("Filament JSON must be a JSON object.")

    raw_type = _first_str(raw, "type")
    if raw_type is not None and raw_type.lower() not in ("filament", "filament_profile"):
        raise ValueError(
            f"Expected a filament profile JSON, got type {raw_type!r}."
        )

    prusa_keys = {
        "temperature",
        "first_layer_temperature",
        "bed_temperature",
        "first_layer_bed_temperature",
        "min_fan_speed",
        "max_fan_speed",
        "extrusion_multiplier",
    }
    orca_keys = {
        "nozzle_temperature",
        "nozzle_temperature_initial_layer",
        "hot_plate_temp",
        "cool_plate_temp",
        "textured_plate_temp",
        "eng_plate_temp",
        "fan_min_speed",
        "fan_max_speed",
        "filament_flow_ratio",
    }
    native_keys = {
        "nozzle_temp_c",
        "nozzle_temp_initial_c",
        "bed_temp_c",
        "bed_temp_initial_c",
        "max_volumetric_speed",
        "flow_ratio",
    }

    has_prusa = any(k in raw for k in prusa_keys)
    has_orca = any(k in raw for k in orca_keys)
    has_native = any(k in raw for k in native_keys)
    has_shared = any(
        k in raw
        for k in ("filament_max_volumetric_speed", "bed_type", "filament_type")
    )
    if not (has_prusa or has_orca or has_native or has_shared):
        raise ValueError(
            "No recognized OrcaSlicer, PrusaSlicer, or PrintHive filament settings were found in JSON."
        )

    if has_native and not (has_prusa or has_orca):
        source_format = "printhive"
    elif has_prusa and not has_orca:
        source_format = "prusa"
    else:
        source_format = "orca"

    preset_key = _infer_preset_key(raw, material_name)
    profile = default_filament_profile(material_name, preset=preset_key)

    raw_bed = _first_str(raw, "bed_type")
    if raw_bed is not None:
        mapped_bed = BED_TYPE_ALIASES.get(raw_bed.lower())
        if mapped_bed is None:
            raise ValueError(f"Unsupported bed_type {raw_bed!r} in filament JSON.")
        profile["bed_type"] = mapped_bed

    nozzle = _first_num(raw, "nozzle_temp_c", "nozzle_temperature", "temperature")
    if nozzle is not None:
        profile["nozzle_temp_c"] = round(nozzle)
        if _first_num(
            raw,
            "nozzle_temp_initial_c",
            "nozzle_temperature_initial_layer",
            "first_layer_temperature",
        ) is None:
            profile["nozzle_temp_initial_c"] = round(nozzle)

    nozzle_init = _first_num(
        raw,
        "nozzle_temp_initial_c",
        "nozzle_temperature_initial_layer",
        "first_layer_temperature",
    )
    if nozzle_init is not None:
        profile["nozzle_temp_initial_c"] = round(nozzle_init)

    temp_key, init_key = BED_TYPE_TEMP_KEYS[profile["bed_type"]]
    bed = _first_num(
        raw,
        "bed_temp_c",
        temp_key,
        "bed_temperature",
        "hot_plate_temp",
        "textured_plate_temp",
        "cool_plate_temp",
        "eng_plate_temp",
    )
    if bed is not None:
        profile["bed_temp_c"] = round(bed)
        if _first_num(
            raw,
            "bed_temp_initial_c",
            init_key,
            "first_layer_bed_temperature",
            "hot_plate_temp_initial_layer",
            "textured_plate_temp_initial_layer",
            "cool_plate_temp_initial_layer",
            "eng_plate_temp_initial_layer",
        ) is None:
            profile["bed_temp_initial_c"] = round(bed)

    bed_init = _first_num(
        raw,
        "bed_temp_initial_c",
        init_key,
        "first_layer_bed_temperature",
        "hot_plate_temp_initial_layer",
        "textured_plate_temp_initial_layer",
        "cool_plate_temp_initial_layer",
        "eng_plate_temp_initial_layer",
    )
    if bed_init is not None:
        profile["bed_temp_initial_c"] = round(bed_init)

    fan_min = _first_num(raw, "fan_min_speed", "min_fan_speed")
    if fan_min is not None:
        profile["fan_min_speed"] = round(fan_min)
    fan_max = _first_num(raw, "fan_max_speed", "max_fan_speed")
    if fan_max is not None:
        profile["fan_max_speed"] = round(fan_max)
    profile["fan_max_speed"] = max(profile["fan_max_speed"], profile["fan_min_speed"])

    max_vol = _first_num(raw, "max_volumetric_speed", "filament_max_volumetric_speed")
    if max_vol is not None and max_vol > 0:
        profile["max_volumetric_speed"] = round(max_vol, 2)

    flow = _first_num(raw, "flow_ratio", "filament_flow_ratio", "extrusion_multiplier")
    if flow is not None:
        profile["flow_ratio"] = round(flow, 3)

    return profile, source_format


def default_filament_profile(
    material_name: str = "PLA",
    preset: str | None = None,
) -> dict[str, Any]:
    """Return UI/API filament profile defaults derived from the Orca preset JSON."""

    preset_key = normalize_filament_preset_key(preset or material_name)
    data = json.loads(
        filament_preset_for_material(material_name, preset=preset_key).read_text(
            encoding="utf-8"
        )
    )
    raw_bed = data.get("bed_type")
    if isinstance(raw_bed, list):
        raw_bed = raw_bed[0] if raw_bed else None
    bed_type = raw_bed if raw_bed in VALID_BED_TYPES else "Hot Plate"

    temp_key, init_key = BED_TYPE_TEMP_KEYS[bed_type]
    fallback_bed = _preset_num(data, "hot_plate_temp", 60.0)
    fallback_bed_init = _preset_num(data, "hot_plate_temp_initial_layer", fallback_bed)
    bed_temp = _preset_num(data, temp_key, fallback_bed)
    bed_temp_init = _preset_num(data, init_key, fallback_bed_init)
    nozzle = _preset_num(data, "nozzle_temperature", 220.0)
    nozzle_init = _preset_num(data, "nozzle_temperature_initial_layer", nozzle)

    return {
        "preset": preset_key,
        "bed_type": bed_type,
        "nozzle_temp_c": round(nozzle),
        "nozzle_temp_initial_c": round(nozzle_init),
        "bed_temp_c": round(bed_temp),
        "bed_temp_initial_c": round(bed_temp_init),
        "fan_min_speed": round(_preset_num(data, "fan_min_speed", 0.0)),
        "fan_max_speed": round(_preset_num(data, "fan_max_speed", 100.0)),
        "max_volumetric_speed": round(
            _preset_num(data, "filament_max_volumetric_speed", 15.0), 2
        ),
        "flow_ratio": round(_preset_num(data, "filament_flow_ratio", 1.0), 3),
    }


def resolve_filament_profile(
    material_name: str,
    raw: str | dict[str, Any] | None,
) -> dict[str, Any]:
    """Merge stored ``materials.filament_profile`` JSON with preset defaults."""

    parsed: dict[str, Any] = {}
    if isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                parsed = loaded
        except ValueError:
            parsed = {}
    elif isinstance(raw, dict):
        parsed = dict(raw)

    preset_hint = parsed.get("preset") if isinstance(parsed.get("preset"), str) else None
    merged = default_filament_profile(material_name, preset=preset_hint)
    if parsed.get("bed_type") in VALID_BED_TYPES:
        merged["bed_type"] = parsed["bed_type"]
    for int_key in (
        "nozzle_temp_c",
        "nozzle_temp_initial_c",
        "bed_temp_c",
        "bed_temp_initial_c",
        "fan_min_speed",
        "fan_max_speed",
    ):
        val = parsed.get(int_key)
        if val is not None:
            merged[int_key] = round(float(val))
    for float_key in ("max_volumetric_speed", "flow_ratio"):
        val = parsed.get(float_key)
        if val is not None:
            merged[float_key] = float(val)
    return merged


def apply_filament_profile_overrides(
    base_filament: dict[str, Any],
    profile: dict[str, Any],
) -> dict[str, Any]:
    """Return a copy of an Orca ``.filament.json`` dict with profile overrides applied."""

    updated = dict(base_filament)
    bed_type = profile["bed_type"]
    if bed_type not in VALID_BED_TYPES:
        bed_type = "Hot Plate"
    bed_temp = str(int(profile["bed_temp_c"]))
    bed_temp_init = str(int(profile["bed_temp_initial_c"]))
    nozzle_temp = int(profile["nozzle_temp_c"])
    nozzle_temp_init = int(profile["nozzle_temp_initial_c"])

    updated["bed_type"] = [bed_type]
    for temp_key, init_key in BED_TYPE_TEMP_KEYS.values():
        updated[temp_key] = [bed_temp]
        updated[init_key] = [bed_temp_init]

    updated["nozzle_temperature"] = [str(nozzle_temp)]
    updated["nozzle_temperature_initial_layer"] = [str(nozzle_temp_init)]
    updated["fan_min_speed"] = [str(int(profile["fan_min_speed"]))]
    updated["fan_max_speed"] = [str(int(profile["fan_max_speed"]))]
    updated["filament_max_volumetric_speed"] = [
        f"{float(profile['max_volumetric_speed']):g}"
    ]
    updated["filament_flow_ratio"] = [f"{float(profile['flow_ratio']):g}"]

    low = _preset_num(updated, "nozzle_temperature_range_low", float(nozzle_temp))
    high = _preset_num(updated, "nozzle_temperature_range_high", float(nozzle_temp_init))
    updated["nozzle_temperature_range_low"] = [
        str(int(min(low, nozzle_temp, nozzle_temp_init)))
    ]
    updated["nozzle_temperature_range_high"] = [
        str(int(max(high, nozzle_temp, nozzle_temp_init)))
    ]
    return updated


def default_settings(profile: str = "standard", printer: str = "prusa-mk4") -> tuple[str, str]:
    """(datadir, settings) pointing at the pinned presets for a FR-05 profile and printer."""

    profiles_dir = default_profiles_dir()
    if profile not in PROFILES:
        raise ValueError(f"unknown profile {profile!r}; expected one of {PROFILES}")
    machine = machine_preset_for_printer(printer)
    settings = f"{profiles_dir / machine};{profiles_dir / (profile + '.process.json')}"
    return str(profiles_dir), settings


class SlicerUnavailableError(RuntimeError):
    """Raised when no Orca Slicer CLI binary can be found."""


class SliceError(RuntimeError):
    """Raised when the Orca Slicer CLI fails."""


def find_orca_slicer() -> str | None:
    """Locate the Orca Slicer CLI binary, or return None."""

    env = os.environ.get("PRINTHIVE_ORCA_SLICER")
    if env and Path(env).exists():
        return env
    for name in ("orca-slicer", "OrcaSlicer"):
        found = shutil.which(name)
        if found:
            return found
    if DEFAULT_MACOS_BUNDLE.exists():
        return str(DEFAULT_MACOS_BUNDLE)
    return None


def slice_stl(
    stl_path: str | Path,
    output_dir: str | Path,
    *,
    binary: str | None = None,
    settings: str | Path | None = None,
    datadir: str | Path | None = None,
    filaments: str | Path | None = None,
    material: str | None = None,
    profile: str = "standard",
    printer: str = "prusa-mk4",
    timeout_s: float = 600.0,
    working_dir: Path | None = None,
) -> Path:
    """Slice one STL with the Orca Slicer CLI and return the produced G-code path.

    ``profile`` selects one of the pinned FR-05 profiles (draft / standard /
    high_strength) and ``printer`` selects the target machine preset from
    ``backend/profiles/``; ``settings``/``datadir`` override the preset bundle
    (env: ``PRINTHIVE_ORCA_SETTINGS`` / ``PRINTHIVE_ORCA_DATADIR``) for custom
    setups. ``working_dir`` isolates files Orca writes in its current directory;
    when provided, relative binary, model, output, datadir, and settings paths
    are resolved to absolute paths before invoking Orca.
    """

    binary = binary or find_orca_slicer()
    if binary is None:
        raise SlicerUnavailableError(
            "Orca Slicer CLI not found; set PRINTHIVE_ORCA_SLICER or install orca-slicer"
        )
    stl_path = Path(stl_path)
    output_dir = Path(output_dir)
    if working_dir is not None:
        if Path(binary).is_file():
            binary = str(Path(binary).resolve())
        stl_path = stl_path.resolve()
        output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    auto_defaults = settings is None and datadir is None
    if auto_defaults:
        datadir, settings = default_settings(profile, printer=printer)
    datadir = datadir or os.environ.get("PRINTHIVE_ORCA_DATADIR")
    settings = settings or os.environ.get("PRINTHIVE_ORCA_SETTINGS")
    if filaments is None and (material is not None or auto_defaults):
        filaments = filament_preset_for_material(material or "PLA")
    if working_dir is not None:
        if datadir:
            datadir = str(Path(datadir).resolve())
        if settings:
            settings = ";".join(
                str(Path(part).resolve()) for part in str(settings).split(";") if part
            )
        if filaments:
            filaments = ";".join(
                str(Path(part).resolve()) for part in str(filaments).split(";") if part
            )

    cmd = [binary, "--allow-rotations", "--slice", "0", "--outputdir", str(output_dir)]
    if datadir:
        cmd += ["--datadir", str(datadir)]
    if settings:
        cmd += ["--load-settings", str(settings)]
    if filaments:
        cmd += ["--load-filaments", str(filaments)]
    cmd.append(str(stl_path))

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False, cwd=working_dir)
        if proc.returncode == 206:
            # Retry with an explicit 90-degree Z rotation for full-plate models whose
            # unrotated orientation exceeds the bed and cannot be auto-arranged with margin.
            rot_cmd = [binary, "--rotate", "90", "--slice", "0", "--outputdir", str(output_dir)]
            if datadir:
                rot_cmd += ["--datadir", str(datadir)]
            if settings:
                rot_cmd += ["--load-settings", str(settings)]
            if filaments:
                rot_cmd += ["--load-filaments", str(filaments)]
            rot_cmd.append(str(stl_path))
            proc = subprocess.run(rot_cmd, capture_output=True, text=True, timeout=timeout_s, check=False, cwd=working_dir)
    except subprocess.TimeoutExpired as exc:
        raise SliceError(f"Orca Slicer timed out after {timeout_s}s slicing {stl_path}") from exc
    if proc.returncode != 0:
        raise SliceError(
            f"Orca Slicer failed (exit {proc.returncode}) slicing {stl_path}: "
            f"{(proc.stdout + proc.stderr).strip()[-2000:]}"
        )

    produced = sorted(output_dir.glob("plate_*.gcode"), key=lambda p: p.stat().st_mtime)
    if not produced:
        produced = sorted(output_dir.glob("*.gcode"), key=lambda p: p.stat().st_mtime)
    if not produced:
        raise SliceError(f"Orca Slicer produced no G-code for {stl_path} in {output_dir}")
    return produced[-1]
