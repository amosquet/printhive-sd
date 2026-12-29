"""Shared pytest fixtures.

STL-driven tests parametrize over every ``*.stl`` file in
``backend/tests/stl`` -- drop any STL files there and the whole batching
pipeline is exercised against them. If the directory is empty the tests skip.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

STL_DIR = Path(__file__).parent / "stl"


@pytest.fixture(autouse=True)
def _reset_rate_limits():
    from backend.operator_api import clear_rate_limits

    clear_rate_limits()
    yield
    clear_rate_limits()


@pytest.fixture
def member_sign_in():
    """Seed a verified member + session row and set session & CSRF cookies on a client.

    Returns a callable ``(db_url, client, *, email=..., organizer=False) -> member_id`` so tests
    that hit endpoints requiring sign-in can authenticate without the OIDC flow.
    """

    def _sign_in(
        db_url: str, client, *, email: str = "student@purdue.edu", organizer: bool = False
    ) -> str:
        from backend.db import open_db
        from backend.operator_api import (
            CSRF_COOKIE,
            SESSION_COOKIE,
            _digest_hex,
            _utc_iso,
        )

        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        member_id = str(uuid4())
        with open_db(db_url) as db:
            db.execute(
                "INSERT INTO members (id, contact_email) VALUES (?, ?)",
                (member_id, email),
            )
            db.execute(
                """INSERT INTO member_identities
                   (provider, subject, member_id, verified_email, organizer, active)
                   VALUES ('purduehackers', ?, ?, ?, ?, 1)""",
                (email, member_id, email, int(organizer)),
            )
            db.execute(
                """INSERT INTO member_sessions
                   (token_hash, provider, subject, organizer, csrf_hash, expires_at)
                   VALUES (?, 'purduehackers', ?, ?, ?, ?)""",
                (
                    _digest_hex(token),
                    email,
                    int(organizer),
                    _digest_hex(csrf),
                    _utc_iso(datetime.now(UTC) + timedelta(days=1)),
                ),
            )
        client.cookies.set(SESSION_COOKIE, token)
        client.cookies.set(CSRF_COOKIE, csrf)
        client.headers["X-CSRF-Token"] = csrf
        return member_id

    return _sign_in


def discover_stl_files() -> list[Path]:
    if STL_DIR.is_dir():
        return sorted(p for p in STL_DIR.iterdir() if p.suffix.lower() == ".stl")
    return []


@pytest.fixture(params=discover_stl_files(), ids=[p.name for p in discover_stl_files()])
def stl_file(request: pytest.FixtureRequest) -> Path:
    """Each STL file in backend/tests/stl, one test case per file."""

    return request.param


@pytest.fixture
def stl_files() -> list[Path]:
    """All STL files in backend/tests/stl (skips if none are present)."""

    paths = discover_stl_files()
    if not paths:
        pytest.skip(f"no .stl files in {STL_DIR}")
    return paths

@pytest.fixture
def seed_test_printers():
    """Provision simulated printers explicitly, matching production's empty fleet."""
    def seed(db):
        db.executemany(
            """INSERT INTO printers
               (id, name, model_key, manufacturer, bed_x_mm, bed_y_mm, bed_z_mm, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'available')""",
            [
                ("bambu-h2d-pro", "Bambu H2D Pro", "bambu-h2d-pro", "Bambu Lab", 350, 320, 325),
                ("prusa-core-one+", "Prusa Core ONE+", "prusa-core-one+", "Prusa Research", 250, 220, 270),
            ],
        )
    return seed
