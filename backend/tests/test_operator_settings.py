"""Tests for HIVE email whitelist and materials/color operator settings."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.db import apply_drizzle_migrations, open_db
from backend.operator_api import _digest_hex, _utc_iso, hash_password
from backend.submissions import create_app


@pytest.fixture
def settings_db(tmp_path, monkeypatch):
    db_path = tmp_path / "settings_test.db"
    url = f"file:{db_path}"
    apply_drizzle_migrations(url)
    monkeypatch.setenv("TURSO_DATABASE_URL", url)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("FRONTEND_ORIGINS", "http://localhost:4321")

    member_id = str(uuid4())
    now_iso = _utc_iso()
    with open_db(url) as db:
        db.execute(
            "INSERT INTO members (id, created_at, updated_at) VALUES (?, ?, ?)",
            (member_id, now_iso, now_iso),
        )
        db.execute(
            """INSERT INTO member_identities
                   (provider, subject, member_id, display_name,
                    password_hash, role, organizer, active)
               VALUES ('hive', 'ops.lead', ?, 'Ops Lead', ?, 'admin', 1, 1)""",
            (member_id, hash_password("long-test-password")),
        )
    return url


def _login_operator(client: TestClient) -> dict[str, str]:
    resp = client.post(
        "/api/auth/operator/login",
        json={"username": "ops.lead", "password": "long-test-password"},
        headers={"Origin": "http://localhost:4321"},
    )
    assert resp.status_code == 200
    return {
        "Origin": "http://localhost:4321",
        "X-CSRF-Token": client.cookies["printhive_csrf"],
    }


def test_hive_whitelist_preview_add_list_and_remove(settings_db):
    with TestClient(create_app()) as client:
        assert client.get("/api/operator/hive-whitelist").status_code == 401
        headers = _login_operator(client)

        with open_db(settings_db) as db:
            db.execute(
                "INSERT INTO hive_whitelist (email) VALUES (?)",
                ("existing@purdue.edu",),
            )

        preview = client.post(
            "/api/operator/hive-whitelist/preview",
            json={
                "raw": (
                    "Purdue Email Address\n"
                    "EXISTING@purdue.edu\n"
                    "alice@purdue.edu\n"
                    "alice@purdue.edu\n"
                    "bob@gmail.com\n"
                    "charlie@purdue.edu"
                )
            },
            headers=headers,
        )
        assert preview.status_code == 200
        assert preview.json() == {
            "emails": ["alice@purdue.edu", "charlie@purdue.edu"],
            "invalid": ["bob@gmail.com"],
            "duplicates": 2,
        }

        added = client.post(
            "/api/operator/hive-whitelist",
            json={"raw": "alice@purdue.edu\ncharlie@purdue.edu\n"},
            headers=headers,
        )
        assert added.status_code == 200
        assert added.json() == {
            "added": 2,
            "emails": [
                "alice@purdue.edu",
                "charlie@purdue.edu",
                "existing@purdue.edu",
            ],
        }

        # Seed a HIVE session and a sign-in magic link for alice@purdue.edu.
        hive_member_id = str(uuid4())
        now_iso = _utc_iso()
        expires_iso = _utc_iso(datetime.now(UTC) + timedelta(hours=1))
        with open_db(settings_db) as db:
            db.execute(
                "INSERT INTO members (id, contact_email, created_at, updated_at) VALUES (?, 'alice@purdue.edu', ?, ?)",
                (hive_member_id, now_iso, now_iso),
            )
            db.execute(
                """INSERT INTO member_identities
                       (provider, subject, member_id, active)
                   VALUES ('hive', 'alice@purdue.edu', ?, 1)""",
                (hive_member_id,),
            )
            db.execute(
                """INSERT INTO member_sessions
                       (token_hash, provider, subject, organizer, expires_at, created_at)
                   VALUES (?, 'hive', 'alice@purdue.edu', 0, ?, ?)""",
                (_digest_hex("alice-session"), expires_iso, now_iso),
            )
            db.execute(
                """INSERT INTO member_links
                       (token_hash, email, member_id, expires_at, created_at)
                   VALUES (?, 'alice@purdue.edu', NULL, ?, ?)""",
                (_digest_hex("alice-link"), expires_iso, now_iso),
            )

        removed = client.delete(
            "/api/operator/hive-whitelist/alice@purdue.edu",
            headers=headers,
        )
        assert removed.status_code == 200
        assert removed.json() == {
            "ok": True,
            "emails": ["charlie@purdue.edu", "existing@purdue.edu"],
        }

        with open_db(settings_db) as db:
            sessions = db.execute(
                "SELECT token_hash FROM member_sessions WHERE subject = 'alice@purdue.edu'"
            ).fetchall()
            links = db.execute(
                "SELECT token_hash FROM member_links WHERE email = 'alice@purdue.edu'"
            ).fetchall()
            assert sessions == []
            assert links == []

        assert (
            client.delete(
                "/api/operator/hive-whitelist/not-purdue@example.com",
                headers=headers,
            ).status_code
            == 400
        )


def test_materials_and_colors_crud_and_defaults(settings_db):
    del settings_db
    with TestClient(create_app()) as client:
        public = client.get("/api/materials")
        assert public.status_code == 200
        mats = public.json()["materials"]
        assert [m["name"] for m in mats] == ["PLA", "PETG"]
        assert mats[0]["is_default"] is True

        assert (
            client.post("/api/materials", json={"name": "ABS"}).status_code == 401
        )

        headers = _login_operator(client)

        dup = client.post(
            "/api/materials", json={"name": "pla"}, headers=headers
        )
        assert dup.status_code == 409

        created = client.post(
            "/api/materials",
            json={
                "name": "ASA",
                "colors": [{"name": "orange", "code": "#f97316"}],
            },
            headers=headers,
        )
        assert created.status_code == 201
        asa = created.json()["material"]
        assert asa["name"] == "ASA"
        assert asa["colors"][0]["is_default"] is True

        # Switch default material to ASA.
        as_default = client.post(
            f"/api/materials/{asa['id']}/default", headers=headers
        )
        assert as_default.status_code == 200
        assert any(
            m["id"] == asa["id"] and m["is_default"]
            for m in as_default.json()["materials"]
        )

        # Cannot delete last color on ASA yet.
        only_color_id = asa["colors"][0]["id"]
        assert (
            client.delete(
                f"/api/materials/{asa['id']}/colors/{only_color_id}",
                headers=headers,
            ).status_code
            == 400
        )

        # Duplicate color fails with 409; adding a second color succeeds.
        assert (
            client.post(
                f"/api/materials/{asa['id']}/colors",
                json={"name": "ORANGE"},
                headers=headers,
            ).status_code
            == 409
        )
        added_col = client.post(
            f"/api/materials/{asa['id']}/colors",
            json={"name": "cobalt", "code": "#1d4ed8"},
            headers=headers,
        )
        assert added_col.status_code == 201
        cobalt = added_col.json()["color"]

        set_def_col = client.post(
            f"/api/materials/{asa['id']}/colors/{cobalt['id']}/default",
            headers=headers,
        )
        assert set_def_col.status_code == 200
        asa_now = next(
            m for m in set_def_col.json()["materials"] if m["id"] == asa["id"]
        )
        assert any(c["id"] == cobalt["id"] and c["is_default"] for c in asa_now["colors"])

        # Deleting the default color promotes the remaining color to default.
        del_col = client.delete(
            f"/api/materials/{asa['id']}/colors/{cobalt['id']}",
            headers=headers,
        )
        assert del_col.status_code == 200
        asa_after = next(
            m for m in del_col.json()["materials"] if m["id"] == asa["id"]
        )
        assert len(asa_after["colors"]) == 1
        assert asa_after["colors"][0]["is_default"] is True

        # Deleting the default material (ASA) promotes the lowest-ID remaining material (PLA).
        del_asa = client.delete(
            f"/api/materials/{asa['id']}", headers=headers
        )
        assert del_asa.status_code == 200
        remaining = del_asa.json()["materials"]
        assert [m["name"] for m in remaining] == ["PLA", "PETG"]
        assert remaining[0]["is_default"] is True

        # Delete PETG, then verify the last remaining material (PLA) cannot be deleted.
        petg_id = remaining[1]["id"]
        assert (
            client.delete(
                f"/api/materials/{petg_id}", headers=headers
            ).status_code
            == 200
        )
        pla_id = remaining[0]["id"]
        assert (
            client.delete(
                f"/api/materials/{pla_id}", headers=headers
            ).status_code
            == 400
        )


def test_material_filament_profile_api_and_slice_invalidation(settings_db):
    with TestClient(create_app()) as client:
        public = client.get("/api/materials")
        assert public.status_code == 200
        body = public.json()
        assert "pla" in body["filament_presets"]
        pla = next(m for m in body["materials"] if m["name"] == "PLA")
        assert pla["filament_profile"]["bed_type"] == "Hot Plate"
        assert pla["filament_profile"]["bed_temp_c"] == 60
        assert pla["filament_profile_customized"] is False

        valid_payload = {
            "preset": "pla",
            "bed_type": "Textured PEI Plate",
            "nozzle_temp_c": 215,
            "nozzle_temp_initial_c": 225,
            "bed_temp_c": 65,
            "bed_temp_initial_c": 65,
            "fan_min_speed": 70,
            "fan_max_speed": 100,
            "max_volumetric_speed": 14.0,
            "flow_ratio": 0.99,
        }

        assert (
            client.put(
                f"/api/materials/{pla['id']}/filament-profile",
                json=valid_payload,
            ).status_code
            == 401
        )

        headers = _login_operator(client)

        bad_bed = client.put(
            f"/api/materials/{pla['id']}/filament-profile",
            json={**valid_payload, "bed_type": "Glass"},
            headers=headers,
        )
        assert bad_bed.status_code == 422

        bad_fans = client.put(
            f"/api/materials/{pla['id']}/filament-profile",
            json={**valid_payload, "fan_min_speed": 90, "fan_max_speed": 50},
            headers=headers,
        )
        assert bad_fans.status_code == 422

        # Seed one queued part_slice and one printing part_slice for PLA.
        now_iso = _utc_iso()
        queued_sub = str(uuid4())
        printing_sub = str(uuid4())
        queued_part = str(uuid4())
        printing_part = str(uuid4())
        queued_slice = str(uuid4())
        printing_slice = str(uuid4())
        with open_db(settings_db) as db:
            for sub_id, status in ((queued_sub, "queued"), (printing_sub, "printing")):
                db.execute(
                    """INSERT INTO print_submissions
                           (id, title, email, notes, request_hash, status, approval_status, created_at, updated_at)
                       VALUES (?, 'Sub', 'student@purdue.edu', '', ?, ?, 'approved', ?, ?)""",
                    (sub_id, f"hash-{sub_id}", status, now_iso, now_iso),
                )
            for part_id, sub_id, lifecycle in (
                (queued_part, queued_sub, "queued"),
                (printing_part, printing_sub, "printing"),
            ):
                db.execute(
                    """INSERT INTO print_submission_parts
                           (id, submission_id, position, filename, file_size_bytes, file_sha256,
                            model, profile, material, color, supports, units, scale_percent,
                            copies, mirror, rotation, lifecycle_status, created_at)
                       VALUES (?, ?, 0, 'part.stl', 10, 'abc', X'00', 'standard', 'PLA', 'black',
                               'operator', 'mm', 100, 1, 0, '[1,0,0,0,1,0,0,0,1]', ?, ?)""",
                    (part_id, sub_id, lifecycle, now_iso),
                )
            for slice_id, part_id in (
                (queued_slice, queued_part),
                (printing_slice, printing_part),
            ):
                db.execute(
                    """INSERT INTO part_slices
                           (id, part_id, printer_model_key, status, gcode, gcode_sha256, created_at, updated_at)
                       VALUES (?, ?, 'prusa-core-one+', 'completed', X'4731', 'deadbeef', ?, ?)""",
                    (slice_id, part_id, now_iso, now_iso),
                )

        updated = client.put(
            f"/api/materials/{pla['id']}/filament-profile",
            json=valid_payload,
            headers=headers,
        )
        assert updated.status_code == 200
        updated_pla = updated.json()["material"]
        assert updated_pla["filament_profile"] == valid_payload
        assert updated_pla["filament_profile_customized"] is True

        with open_db(settings_db) as db:
            q_row = db.execute(
                "SELECT status, gcode FROM part_slices WHERE id = ?", (queued_slice,)
            ).fetchone()
            p_row = db.execute(
                "SELECT status, gcode FROM part_slices WHERE id = ?", (printing_slice,)
            ).fetchone()
            assert q_row[0] == "pending"
            assert q_row[1] is None
            assert p_row[0] == "completed"
            assert p_row[1] is not None


def test_import_filament_profile_endpoint_orca_prusa_and_random_color(settings_db):
    from backend.operator_settings import resolve_color_code

    assert resolve_color_code("random") == "#94a3b8"
    assert resolve_color_code("Random") == "#94a3b8"

    with TestClient(create_app()) as client:
        mats = client.get("/api/materials").json()["materials"]
        pla = next(m for m in mats if m["name"] == "PLA")

        orca_json = json.dumps(
            {
                "type": "filament",
                "filament_type": ["PLA"],
                "bed_type": ["Textured PEI Plate"],
                "textured_plate_temp": ["64"],
                "textured_plate_temp_initial_layer": ["68"],
                "nozzle_temperature": ["212"],
                "nozzle_temperature_initial_layer": ["222"],
                "fan_min_speed": ["80"],
                "fan_max_speed": ["100"],
                "filament_max_volumetric_speed": ["16"],
                "filament_flow_ratio": ["0.99"],
            }
        )
        assert (
            client.post(
                f"/api/materials/{pla['id']}/filament-profile/import",
                json={"profile_json": orca_json},
            ).status_code
            == 401
        )

        headers = _login_operator(client)

        res_orca = client.post(
            f"/api/materials/{pla['id']}/filament-profile/import",
            json={"profile_json": orca_json},
            headers=headers,
        )
        assert res_orca.status_code == 200, res_orca.text
        body_orca = res_orca.json()
        assert body_orca["imported_from"] == "orca"
        assert body_orca["material"]["filament_profile"]["bed_type"] == "Textured PEI Plate"
        assert body_orca["material"]["filament_profile"]["bed_temp_c"] == 64

        res_prusa = client.post(
            f"/api/materials/{pla['id']}/filament-profile/import",
            json={
                "profile_json": {
                    "filament_type": "PLA",
                    "temperature": 218,
                    "first_layer_temperature": 228,
                    "bed_temperature": 62,
                    "first_layer_bed_temperature": 65,
                    "min_fan_speed": 90,
                    "max_fan_speed": 100,
                    "filament_max_volumetric_speed": 14,
                    "extrusion_multiplier": 0.97,
                }
            },
            headers=headers,
        )
        assert res_prusa.status_code == 200, res_prusa.text
        body_prusa = res_prusa.json()
        assert body_prusa["imported_from"] == "prusa"
        assert body_prusa["material"]["filament_profile"]["nozzle_temp_c"] == 218
        assert body_prusa["material"]["filament_profile"]["flow_ratio"] == 0.97

        bad_json = client.post(
            f"/api/materials/{pla['id']}/filament-profile/import",
            json={"profile_json": "{not valid json"},
            headers=headers,
        )
        assert bad_json.status_code == 400

        # Operators can set "random" as the default colour for any material (and switch back).
        set_random = client.post(
            f"/api/materials/{pla['id']}/colors/random/default",
            headers=headers,
        )
        assert set_random.status_code == 200, set_random.text
        pla_after = next(m for m in set_random.json()["materials"] if m["id"] == pla["id"])
        default_colors = [c for c in pla_after["colors"] if c["is_default"]]
        assert len(default_colors) == 1
        assert default_colors[0]["name"] == "random"

        # Calling random/default again promotes existing row without duplicating.
        set_random_again = client.post(
            f"/api/materials/{pla['id']}/colors/random/default",
            headers=headers,
        )
        assert set_random_again.status_code == 200
        pla_again = next(m for m in set_random_again.json()["materials"] if m["id"] == pla["id"])
        assert sum(1 for c in pla_again["colors"] if c["name"] == "random") == 1
