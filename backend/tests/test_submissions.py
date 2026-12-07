"""Integration tests for print submission intake against Turso / libSQL."""

import json
from hashlib import sha256
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.db import apply_drizzle_migrations, open_db
from backend.submissions import create_app


@pytest.fixture
def turso_local_db(tmp_path, monkeypatch):
    db_path = tmp_path / "test_printhive.db"
    url = f"file:{db_path}"
    apply_drizzle_migrations(url)
    monkeypatch.setenv("TURSO_DATABASE_URL", url)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    return url


def test_anonymous_submission_is_rejected(turso_local_db):
    details = {
        "id": str(uuid4()),
        "title": "Anon print",
        "email": "student@purdue.edu",
        "notes": "",
        "parts": [
            {
                "profile": "standard",
                "material": "PLA",
                "color": "White",
                "supports": "operator",
                "supportAngle": None,
                "units": "mm",
                "scalePercent": 100,
                "copies": 1,
                "mirror": False,
                "rotation": [1, 0, 0, 0, 1, 0, 0, 0, 1],
            }
        ],
    }
    models = [("models", ("cube.stl", b"STL fixture"))]
    with TestClient(create_app()) as anon:
        response = anon.post(
            "/api/prints", data={"submission": json.dumps(details)}, files=models
        )
        assert response.status_code == 401

    with open_db(turso_local_db) as db:
        assert db.execute("SELECT count(*) FROM print_submissions").fetchone()[0] == 0


def test_upload_saves_parts_and_retry_returns_same_id(turso_local_db, member_sign_in):
    request_id = str(uuid4())
    part = {
        "profile": "standard",
        "material": "PLA",
        "color": "White",
        "supports": "operator",
        "supportAngle": None,
        "units": "mm",
        "scalePercent": 100,
        "copies": 2,
        "mirror": False,
        "rotation": [1, 0, 0, 0, 1, 0, 0, 0, 1],
    }
    details = {
        "id": request_id,
        "title": "Test plate",
        "email": "student@purdue.edu",
        "notes": "Keep flat",
        "parts": [part, {**part, "profile": "draft", "mirror": True}],
    }
    models = [
        ("models", ("cube.stl", b"STL fixture")),
        ("models", ("bracket.obj", b"OBJ fixture")),
    ]
    with TestClient(create_app()) as client:
        member_sign_in(turso_local_db, client)
        bad = client.post(
            "/api/prints",
            data={"submission": json.dumps(details)},
            files=[models[0], ("models", ("not-a-model.txt", b"invalid"))],
        )
        assert bad.status_code == 422

        for _ in range(2):
            response = client.post(
                "/api/prints", data={"submission": json.dumps(details)}, files=models
            )
            assert response.status_code == 201
            assert response.json() == {"id": request_id, "status": "submitted"}

        details["title"] = "Different print"
        conflict = client.post(
            "/api/prints", data={"submission": json.dumps(details)}, files=models
        )
        assert conflict.status_code == 409

    with open_db(turso_local_db) as db:
        submissions = db.execute(
            "SELECT id, title, notes, email, status, priority FROM print_submissions"
        ).fetchall()
        assert submissions == [
            (request_id, "Test plate", "Keep flat", "student@purdue.edu", "submitted", 0.0)
        ]

        parts = db.execute(
            """SELECT filename, file_size_bytes, file_sha256, profile, material,
                      color, supports, support_angle, units, scale_percent,
                      copies, mirror, rotation, model
               FROM print_submission_parts
               WHERE submission_id = ?
               ORDER BY position""",
            (request_id,),
        ).fetchall()
        assert parts == [
            (
                "cube.stl",
                len(b"STL fixture"),
                sha256(b"STL fixture").hexdigest(),
                "standard",
                "PLA",
                "White",
                "operator",
                None,
                "mm",
                100.0,
                2,
                0,
                json.dumps([1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]),
                b"STL fixture",
            ),
            (
                "bracket.obj",
                len(b"OBJ fixture"),
                sha256(b"OBJ fixture").hexdigest(),
                "draft",
                "PLA",
                "White",
                "operator",
                None,
                "mm",
                100.0,
                2,
                1,
                json.dumps([1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]),
                b"OBJ fixture",
            ),
        ]
