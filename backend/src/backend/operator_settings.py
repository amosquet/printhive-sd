"""Operator settings endpoints for HIVE email whitelist and materials management."""

from __future__ import annotations

import json
import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .batching.slicer import (
    FILAMENT_PRESETS,
    VALID_BED_TYPES,
    default_filament_profile,
    normalize_filament_preset_key,
    parse_filament_profile_json,
    resolve_filament_profile,
)
from .db import open_db
from .member_auth import _purdue_email
from .operator_api import (
    _database_config,
    _dict_one,
    _dicts,
    _utc_iso,
    current_operator,
    mutation_operator,
)

router = APIRouter(prefix="/api", tags=["settings"])

SWATCH_COLOR_CODES: dict[str, str] = {
    "black": "#353832",
    "white": "#ffffff",
    "yellow": "#edc54d",
    "red": "#c9493b",
    "blue": "#2563eb",
    "green": "#22c55e",
    "orange": "#f97316",
    "purple": "#a855f7",
    "gray": "#6b7280",
    "grey": "#6b7280",
    "silver": "#9ca3af",
    "gold": "#eab308",
    "pink": "#ec4899",
    "cyan": "#06b6d4",
    "brown": "#854d0e",
    "clear": "#e2e8f0",
    "random": "#94a3b8",
}

_DEFAULT_MATERIALS: tuple[tuple[str, bool, tuple[tuple[str, str, bool], ...]], ...] = (
    (
        "PLA",
        True,
        (
            ("black", "#353832", True),
            ("white", "#ffffff", False),
            ("yellow", "#edc54d", False),
            ("red", "#c9493b", False),
        ),
    ),
    (
        "PETG",
        False,
        (
            ("black", "#353832", True),
            ("white", "#ffffff", False),
            ("gray", "#6b7280", False),
            ("blue", "#2563eb", False),
        ),
    ),
)

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HEX_COLOR_RE = re.compile(r"^#([0-9a-f]{3}|[0-9a-f]{6})$", re.IGNORECASE)
_HEADER_LINE_RE = re.compile(r"^(?:purdue\s+)?e-?mail(?:\s+address(?:es)?)?$", re.IGNORECASE)


def resolve_color_code(name: str, custom_code: str | None = None) -> str:
    if custom_code and _HEX_COLOR_RE.match(custom_code.strip()):
        return custom_code.strip()
    lower = (name or "").strip().lower()
    if lower in SWATCH_COLOR_CODES:
        return SWATCH_COLOR_CODES[lower]
    if _HEX_COLOR_RE.match(lower):
        return lower
    return "#686d60"


def _sanitize_name(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise HTTPException(400, f"Invalid {field_name}.")
    trimmed = value.strip()
    if not 1 <= len(trimmed) <= 50:
        raise HTTPException(400, f"{field_name} must be between 1 and 50 characters.")
    if _CONTROL_CHAR_RE.search(trimmed):
        raise HTTPException(400, f"Invalid characters in {field_name.lower()}.")
    return trimmed


def _sanitize_code(value: Any, name: str) -> str:
    if isinstance(value, str) and value.strip():
        trimmed = value.strip()
        if len(trimmed) > 50:
            raise HTTPException(400, "Color code must be at most 50 characters.")
        if _CONTROL_CHAR_RE.search(trimmed):
            raise HTTPException(400, "Invalid color code.")
        return trimmed
    return resolve_color_code(name)


def seed_material_defaults(db) -> None:
    """Seed PLA and PETG with default swatches when the materials table is empty."""

    count_row = db.execute("SELECT COUNT(*) FROM materials").fetchone()
    if count_row and int(count_row[0]) > 0:
        return
    now_iso = _utc_iso()
    for name, is_default, colors in _DEFAULT_MATERIALS:
        row = db.execute(
            """INSERT INTO materials (name, is_default, created_at)
               VALUES (?, ?, ?)
               RETURNING id""",
            (name, int(is_default), now_iso),
        ).fetchone()
        material_id = int(row[0])
        for color_name, code, color_default in colors:
            db.execute(
                """INSERT INTO material_colors
                       (material_id, name, code, is_default, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (material_id, color_name, code, int(color_default), now_iso),
            )


def _list_materials_with_colors(db) -> list[dict[str, Any]]:
    materials = _dicts(
        db.execute(
            "SELECT id, name, is_default, filament_profile, created_at FROM materials ORDER BY id ASC"
        )
    )
    colors = _dicts(
        db.execute(
            """SELECT id, material_id, name, code, is_default, created_at
               FROM material_colors
               ORDER BY id ASC"""
        )
    )
    by_material: dict[int, list[dict[str, Any]]] = {}
    for col in colors:
        mat_id = int(col["material_id"])
        by_material.setdefault(mat_id, []).append(
            {
                "id": int(col["id"]),
                "material_id": mat_id,
                "name": col["name"],
                "code": col["code"],
                "is_default": bool(col["is_default"]),
            }
        )

    has_default_material = any(bool(m["is_default"]) for m in materials)
    result: list[dict[str, Any]] = []
    for idx, mat in enumerate(materials):
        mat_id = int(mat["id"])
        mat_colors = by_material.get(mat_id, [])
        if mat_colors and not any(c["is_default"] for c in mat_colors):
            mat_colors[0]["is_default"] = True
        result.append(
            {
                "id": mat_id,
                "name": mat["name"],
                "is_default": bool(mat["is_default"])
                if has_default_material
                else idx == 0,
                "filament_profile": resolve_filament_profile(
                    mat["name"], mat.get("filament_profile")
                ),
                "filament_profile_customized": bool(mat.get("filament_profile")),
                "colors": mat_colors,
            }
        )
    return result


def _list_hive_emails(db) -> list[str]:
    rows = db.execute("SELECT email FROM hive_whitelist ORDER BY email ASC").fetchall()
    return [row[0] for row in rows]


def _parse_hive_preview(db, raw: str) -> dict[str, Any]:
    existing = set(_list_hive_emails(db))
    emails: list[str] = []
    invalid: list[str] = []
    duplicates = 0
    for line in raw.splitlines():
        value = line.strip()
        if not value or _HEADER_LINE_RE.match(value):
            continue
        email = _purdue_email(value)
        if not email:
            invalid.append(value)
        elif email in existing:
            duplicates += 1
        else:
            existing.add(email)
            emails.append(email)
    return {"emails": emails, "invalid": invalid, "duplicates": duplicates}


class HiveWhitelistPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    raw: str = Field(max_length=16000)


class ColorInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    code: str | None = None
    is_default: bool = False


class FilamentProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preset: str = "pla"
    bed_type: str = "Hot Plate"
    nozzle_temp_c: int = Field(ge=150, le=350)
    nozzle_temp_initial_c: int = Field(ge=150, le=350)
    bed_temp_c: int = Field(ge=0, le=150)
    bed_temp_initial_c: int = Field(ge=0, le=150)
    fan_min_speed: int = Field(ge=0, le=100)
    fan_max_speed: int = Field(ge=0, le=100)
    max_volumetric_speed: float = Field(gt=0, le=100)
    flow_ratio: float = Field(ge=0.5, le=1.5)

    @field_validator("preset")
    @classmethod
    def _validate_preset(cls, value: str) -> str:
        key = value.strip().lower()
        if key not in FILAMENT_PRESETS:
            raise ValueError(f"Unsupported filament preset {value!r}")
        return normalize_filament_preset_key(key)

    @field_validator("bed_type")
    @classmethod
    def _validate_bed_type(cls, value: str) -> str:
        if value not in VALID_BED_TYPES:
            raise ValueError(f"Unsupported bed_type {value!r}")
        return value

    @model_validator(mode="after")
    def _validate_fan_range(self) -> FilamentProfileRequest:
        if self.fan_min_speed > self.fan_max_speed:
            raise ValueError("fan_min_speed cannot exceed fan_max_speed")
        return self


class ImportFilamentProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_json: dict[str, Any] | str


class AddMaterialRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    is_default: bool = False
    colors: list[ColorInput | str] | None = None
    filament_profile: FilamentProfileRequest | None = None


class AddColorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    code: str | None = None
    is_default: bool = False


@router.get("/operator/hive-whitelist")
def list_hive_whitelist(
    request: Request,
    operator: Annotated[dict[str, Any], Depends(current_operator)],
) -> dict[str, Any]:
    del operator
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        return {"emails": _list_hive_emails(db)}


@router.post("/operator/hive-whitelist/preview")
def preview_hive_whitelist(
    payload: HiveWhitelistPayload,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    del operator
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        return _parse_hive_preview(db, payload.raw)


@router.post("/operator/hive-whitelist")
def add_hive_whitelist(
    payload: HiveWhitelistPayload,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    del operator
    db_url, auth_token = _database_config(request)
    now_iso = _utc_iso()
    with open_db(db_url, auth_token=auth_token) as db:
        preview = _parse_hive_preview(db, payload.raw)
        added = 0
        for email in preview["emails"]:
            row = db.execute(
                """INSERT INTO hive_whitelist (email, added_at)
                   VALUES (?, ?)
                   ON CONFLICT (email) DO NOTHING
                   RETURNING email""",
                (email, now_iso),
            ).fetchone()
            if row is not None:
                added += 1
        return {"added": added, "emails": _list_hive_emails(db)}


@router.delete("/operator/hive-whitelist/{email}")
def remove_hive_whitelist(
    email: str,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    del operator
    normalized = _purdue_email(email)
    if not normalized:
        raise HTTPException(400, "Enter a valid @purdue.edu email address.")
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        db.execute("DELETE FROM hive_whitelist WHERE email = ?", (normalized,))
        db.execute(
            "DELETE FROM member_sessions WHERE provider = 'hive' AND subject = ?",
            (normalized,),
        )
        db.execute(
            "DELETE FROM member_links WHERE email = ? AND member_id IS NULL",
            (normalized,),
        )
        return {"ok": True, "emails": _list_hive_emails(db)}


@router.get("/materials")
def list_materials(request: Request) -> dict[str, Any]:
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        return {
            "materials": _list_materials_with_colors(db),
            "filament_presets": {
                key: default_filament_profile(key, preset=key)
                for key in ("pla", "petg", "abs", "asa", "tpu")
            },
        }


@router.post("/materials", status_code=201)
def create_material(
    payload: AddMaterialRequest,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    del operator
    name = _sanitize_name(payload.name, "Material name")
    now_iso = _utc_iso()
    db_url, auth_token = _database_config(request)

    with open_db(db_url, auth_token=auth_token) as db:
        existing = db.execute(
            "SELECT id FROM materials WHERE LOWER(name) = LOWER(?)", (name,)
        ).fetchone()
        if existing is not None:
            raise HTTPException(409, "A material with this name already exists.")

        default_count = int(
            db.execute(
                "SELECT COUNT(*) FROM materials WHERE is_default = 1"
            ).fetchone()[0]
        )
        is_default = payload.is_default or default_count == 0
        if is_default:
            db.execute("UPDATE materials SET is_default = 0 WHERE is_default = 1")

        profile_json = (
            json.dumps(payload.filament_profile.model_dump())
            if payload.filament_profile is not None
            else None
        )
        created = _dict_one(
            db.execute(
                """INSERT INTO materials (name, is_default, filament_profile, created_at)
                   VALUES (?, ?, ?, ?)
                   RETURNING id, name, is_default, filament_profile""",
                (name, int(is_default), profile_json, now_iso),
            )
        )
        material_id = int(created["id"])

        color_entries: list[tuple[str, str, bool]] = []
        if payload.colors:
            explicit_idx = next(
                (
                    idx
                    for idx, item in enumerate(payload.colors)
                    if isinstance(item, ColorInput) and item.is_default
                ),
                0,
            )
            seen_names: set[str] = set()
            for idx, item in enumerate(payload.colors):
                if isinstance(item, str):
                    c_name = _sanitize_name(item, "Colour name")
                    c_code = resolve_color_code(c_name)
                else:
                    c_name = _sanitize_name(item.name, "Colour name")
                    c_code = _sanitize_code(item.code, c_name)
                if c_name.lower() in seen_names:
                    raise HTTPException(
                        409, "That colour is already listed for this material."
                    )
                seen_names.add(c_name.lower())
                color_entries.append((c_name, c_code, idx == explicit_idx))
        else:
            color_entries.append(("black", resolve_color_code("black"), True))

        created_colors: list[dict[str, Any]] = []
        for c_name, c_code, c_default in color_entries:
            col = _dict_one(
                db.execute(
                    """INSERT INTO material_colors
                           (material_id, name, code, is_default, created_at)
                       VALUES (?, ?, ?, ?, ?)
                       RETURNING id, material_id, name, code, is_default""",
                    (material_id, c_name, c_code, int(c_default), now_iso),
                )
            )
            created_colors.append(
                {
                    "id": int(col["id"]),
                    "material_id": int(col["material_id"]),
                    "name": col["name"],
                    "code": col["code"],
                    "is_default": bool(col["is_default"]),
                }
            )

        material_obj = {
            "id": material_id,
            "name": created["name"],
            "is_default": bool(created["is_default"]),
            "filament_profile": resolve_filament_profile(
                created["name"], created.get("filament_profile")
            ),
            "filament_profile_customized": bool(created.get("filament_profile")),
            "colors": created_colors,
        }
        return {"material": material_obj, "materials": _list_materials_with_colors(db)}


def _save_material_filament_profile(
    db, material_id: int, profile_data: dict[str, Any]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    existing = _dict_one(
        db.execute("SELECT id, name FROM materials WHERE id = ?", (material_id,))
    )
    if existing is None:
        raise HTTPException(404, "Material not found.")
    now_iso = _utc_iso()
    db.execute(
        "UPDATE materials SET filament_profile = ? WHERE id = ?",
        (json.dumps(profile_data), material_id),
    )
    # Re-queue unprinted slices for this material so updated temperatures/speeds take effect.
    db.execute(
        """UPDATE part_slices
           SET status = 'pending',
               claim_token = NULL,
               lease_until = NULL,
               gcode = NULL,
               gcode_sha256 = NULL,
               duration_s = NULL,
               filament_mm = NULL,
               error = NULL,
               updated_at = ?
           WHERE part_id IN (
               SELECT id FROM print_submission_parts
               WHERE LOWER(material) = LOWER(?)
                 AND lifecycle_status IN ('submitted', 'slicing', 'queued', 'requeued')
           )""",
        (now_iso, existing["name"]),
    )
    materials = _list_materials_with_colors(db)
    updated = next(m for m in materials if m["id"] == material_id)
    return updated, materials


@router.put("/materials/{material_id}/filament-profile")
def update_material_filament_profile(
    material_id: int,
    payload: FilamentProfileRequest,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    del operator
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        updated, materials = _save_material_filament_profile(
            db, material_id, payload.model_dump()
        )
        return {"material": updated, "materials": materials}


@router.post("/materials/{material_id}/filament-profile/import")
def import_material_filament_profile(
    material_id: int,
    payload: ImportFilamentProfileRequest,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    del operator
    raw_obj: Any = payload.profile_json
    if isinstance(raw_obj, str):
        try:
            raw_obj = json.loads(raw_obj)
        except ValueError as exc:
            raise HTTPException(400, "Invalid JSON syntax in filament profile.") from exc
    if not isinstance(raw_obj, dict):
        raise HTTPException(400, "Filament profile JSON must be an object.")

    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        existing = _dict_one(
            db.execute("SELECT id, name FROM materials WHERE id = ?", (material_id,))
        )
        if existing is None:
            raise HTTPException(404, "Material not found.")
        try:
            parsed, source_format = parse_filament_profile_json(
                raw_obj, material_name=str(existing["name"])
            )
            validated = FilamentProfileRequest.model_validate(parsed)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        updated, materials = _save_material_filament_profile(
            db, material_id, validated.model_dump()
        )
        return {
            "material": updated,
            "materials": materials,
            "imported_from": source_format,
        }


@router.delete("/materials/{material_id}")
def delete_material(
    material_id: int,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    del operator
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        total = int(db.execute("SELECT COUNT(*) FROM materials").fetchone()[0])
        if total <= 1:
            raise HTTPException(400, "At least one material must remain.")
        existing = _dict_one(
            db.execute(
                "SELECT id, is_default FROM materials WHERE id = ?", (material_id,)
            )
        )
        if existing is None:
            raise HTTPException(404, "Material not found.")
        db.execute("DELETE FROM materials WHERE id = ?", (material_id,))
        if existing["is_default"]:
            db.execute(
                """UPDATE materials
                   SET is_default = 1
                   WHERE id = (SELECT id FROM materials ORDER BY id ASC LIMIT 1)"""
            )
        return {"ok": True, "materials": _list_materials_with_colors(db)}


@router.post("/materials/{material_id}/default")
def make_default_material(
    material_id: int,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    del operator
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        existing = db.execute(
            "SELECT id FROM materials WHERE id = ?", (material_id,)
        ).fetchone()
        if existing is None:
            raise HTTPException(404, "Material not found.")
        db.execute("UPDATE materials SET is_default = 0 WHERE is_default = 1")
        db.execute("UPDATE materials SET is_default = 1 WHERE id = ?", (material_id,))
        return {"materials": _list_materials_with_colors(db)}


@router.post("/materials/{material_id}/colors", status_code=201)
def create_material_color(
    material_id: int,
    payload: AddColorRequest,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    del operator
    name = _sanitize_name(payload.name, "Colour name")
    code = _sanitize_code(payload.code, name)
    now_iso = _utc_iso()
    db_url, auth_token = _database_config(request)

    with open_db(db_url, auth_token=auth_token) as db:
        material = db.execute(
            "SELECT id FROM materials WHERE id = ?", (material_id,)
        ).fetchone()
        if material is None:
            raise HTTPException(404, "Material not found.")
        existing = db.execute(
            """SELECT id FROM material_colors
               WHERE material_id = ? AND LOWER(name) = LOWER(?)""",
            (material_id, name),
        ).fetchone()
        if existing is not None:
            raise HTTPException(
                409, "That colour is already available for this material."
            )
        default_count = int(
            db.execute(
                """SELECT COUNT(*) FROM material_colors
                   WHERE material_id = ? AND is_default = 1""",
                (material_id,),
            ).fetchone()[0]
        )
        is_default = payload.is_default or default_count == 0
        if is_default:
            db.execute(
                """UPDATE material_colors
                   SET is_default = 0
                   WHERE material_id = ? AND is_default = 1""",
                (material_id,),
            )
        col = _dict_one(
            db.execute(
                """INSERT INTO material_colors
                       (material_id, name, code, is_default, created_at)
                   VALUES (?, ?, ?, ?, ?)
                   RETURNING id, material_id, name, code, is_default""",
                (material_id, name, code, int(is_default), now_iso),
            )
        )
        color_obj = {
            "id": int(col["id"]),
            "material_id": int(col["material_id"]),
            "name": col["name"],
            "code": col["code"],
            "is_default": bool(col["is_default"]),
        }
        return {"color": color_obj, "materials": _list_materials_with_colors(db)}


@router.delete("/materials/{material_id}/colors/{color_id}")
def delete_material_color(
    material_id: int,
    color_id: int,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    del operator
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        material = db.execute(
            "SELECT id FROM materials WHERE id = ?", (material_id,)
        ).fetchone()
        if material is None:
            raise HTTPException(404, "Material not found.")
        total = int(
            db.execute(
                "SELECT COUNT(*) FROM material_colors WHERE material_id = ?",
                (material_id,),
            ).fetchone()[0]
        )
        existing = _dict_one(
            db.execute(
                """SELECT id, is_default FROM material_colors
                   WHERE id = ? AND material_id = ?""",
                (color_id, material_id),
            )
        )
        if existing is None:
            raise HTTPException(404, "Colour not found.")
        if total <= 1:
            raise HTTPException(400, "Each material must have at least one colour.")
        db.execute(
            "DELETE FROM material_colors WHERE id = ? AND material_id = ?",
            (color_id, material_id),
        )
        if existing["is_default"]:
            db.execute(
                """UPDATE material_colors
                   SET is_default = 1
                   WHERE id = (
                       SELECT id FROM material_colors
                       WHERE material_id = ?
                       ORDER BY id ASC
                       LIMIT 1
                   )""",
                (material_id,),
            )
        return {"ok": True, "materials": _list_materials_with_colors(db)}


@router.post("/materials/{material_id}/colors/random/default")
def make_random_default_material_color(
    material_id: int,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    del operator
    db_url, auth_token = _database_config(request)
    now_iso = _utc_iso()
    with open_db(db_url, auth_token=auth_token) as db:
        material = db.execute(
            "SELECT id FROM materials WHERE id = ?", (material_id,)
        ).fetchone()
        if material is None:
            raise HTTPException(404, "Material not found.")
        db.execute(
            """UPDATE material_colors
               SET is_default = 0
               WHERE material_id = ? AND is_default = 1""",
            (material_id,),
        )
        existing = db.execute(
            """SELECT id FROM material_colors
               WHERE material_id = ? AND LOWER(name) = 'random'""",
            (material_id,),
        ).fetchone()
        if existing is not None:
            db.execute(
                """UPDATE material_colors
                   SET is_default = 1
                   WHERE id = ? AND material_id = ?""",
                (int(existing[0]), material_id),
            )
        else:
            db.execute(
                """INSERT INTO material_colors
                       (material_id, name, code, is_default, created_at)
                   VALUES (?, 'random', ?, 1, ?)""",
                (material_id, SWATCH_COLOR_CODES["random"], now_iso),
            )
        return {"materials": _list_materials_with_colors(db)}


@router.post("/materials/{material_id}/colors/{color_id}/default")
def make_default_material_color(
    material_id: int,
    color_id: int,
    request: Request,
    operator: Annotated[dict[str, Any], Depends(mutation_operator)],
) -> dict[str, Any]:
    del operator
    db_url, auth_token = _database_config(request)
    with open_db(db_url, auth_token=auth_token) as db:
        material = db.execute(
            "SELECT id FROM materials WHERE id = ?", (material_id,)
        ).fetchone()
        if material is None:
            raise HTTPException(404, "Material not found.")
        existing = db.execute(
            """SELECT id FROM material_colors
               WHERE id = ? AND material_id = ?""",
            (color_id, material_id),
        ).fetchone()
        if existing is None:
            raise HTTPException(404, "Colour not found.")
        db.execute(
            """UPDATE material_colors
               SET is_default = 0
               WHERE material_id = ? AND is_default = 1""",
            (material_id,),
        )
        db.execute(
            """UPDATE material_colors
               SET is_default = 1
               WHERE id = ? AND material_id = ?""",
            (color_id, material_id),
        )
        return {"materials": _list_materials_with_colors(db)}
