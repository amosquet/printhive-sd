"""Tests for HIVE email whitelist and materials/color operator settings."""

from __future__ import annotations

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
