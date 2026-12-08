"""Turso / libSQL connection and Drizzle migration helpers."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import libsql

REMOTE_SCHEMES = ("libsql://", "https://", "http://", "ws://", "wss://")


def get_database_config() -> tuple[str, str | None]:
    """Read Turso/libSQL connection settings from the environment."""
    url = (
        os.environ.get("TURSO_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    ).strip()
    if not url:
        raise RuntimeError(
            "Set TURSO_DATABASE_URL in backend/.env before starting the print API."
        )
    auth_token = (os.environ.get("TURSO_AUTH_TOKEN") or "").strip() or None
    return url, auth_token


def _normalize_target(url: str) -> tuple[str, bool]:
    if url.startswith(REMOTE_SCHEMES):
        return url, True
    if url.startswith("file://"):
        return url.removeprefix("file://"), False
    if url.startswith("file:"):
        return url.removeprefix("file:"), False
    return url, False


def connect_db(url: str, auth_token: str | None = None) -> libsql.Connection:
    """Open a libSQL connection to a remote Turso DB or local SQLite file."""
    target, is_remote = _normalize_target(url)
    if is_remote:
        conn = libsql.connect(target, auth_token=auth_token or "")
    else:
        conn = libsql.connect(target)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def open_db(
    url: str, auth_token: str | None = None
) -> Iterator[libsql.Connection]:
    """Transactional context manager that always commits/rolls back and closes."""
    conn = connect_db(url, auth_token=auth_token)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def apply_drizzle_migrations(
    url: str,
    auth_token: str | None = None,
    migrations_dir: Path | None = None,
) -> None:
    """Apply Drizzle-generated SQL migration files to a libSQL database."""
    folder = migrations_dir or (
        Path(__file__).resolve().parents[3] / "frontend" / "drizzle"
    )
    sql_files = sorted(folder.glob("*.sql"))
    if not sql_files:
        raise FileNotFoundError(f"No Drizzle SQL migrations found in {folder}")

    with open_db(url, auth_token=auth_token) as conn:
        for sql_file in sql_files:
            raw = sql_file.read_text(encoding="utf-8")
            for statement in raw.split("--> statement-breakpoint"):
                stmt = statement.strip()
                if stmt:
                    conn.execute(stmt)


# A start command must refer to a nonempty plate whose every part is approved.
APPROVED_BATCHES_CTE = """WITH approved_batch_items AS (
    SELECT items.batch_id
    FROM dispatch_batch_items items
    LEFT JOIN print_submission_parts parts ON parts.id = items.part_id
    LEFT JOIN print_submissions submissions ON submissions.id = parts.submission_id
    GROUP BY items.batch_id
    HAVING COUNT(*) = SUM(CASE WHEN submissions.approval_status = 'approved' THEN 1 ELSE 0 END)
)
"""
