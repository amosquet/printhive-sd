"""Turso / libSQL connection and Drizzle migration helpers."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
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
        try:
            conn.execute("PRAGMA busy_timeout = 10000")
        except (ValueError, RuntimeError, OSError):
            pass
        if ":memory:" not in target:
            try:
                conn.execute("PRAGMA journal_mode = WAL")
            except (ValueError, RuntimeError, OSError):
                pass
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


def _is_pragma_statement(stmt: str) -> bool:
    for line in stmt.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        return stripped.upper().startswith("PRAGMA")
    return False


def apply_drizzle_migrations(
    url: str,
    auth_token: str | None = None,
    migrations_dir: Path | None = None,
) -> None:
    """Apply Drizzle-generated SQL migration files idempotently to a libSQL DB."""
    folder = migrations_dir or (
        Path(__file__).resolve().parents[3] / "frontend" / "drizzle"
    )
    sql_files = sorted(folder.glob("*.sql"))
    if not sql_files:
        raise FileNotFoundError(f"No Drizzle SQL migrations found in {folder}")

    with open_db(url, auth_token=auth_token) as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS "__drizzle_migrations" (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   hash TEXT NOT NULL,
                   created_at NUMERIC
               )"""
        )
        conn.commit()
        applied = {
            str(row[0])
            for row in conn.execute(
                'SELECT hash FROM "__drizzle_migrations"'
            ).fetchall()
        }
        for sql_file in sql_files:
            raw = sql_file.read_text(encoding="utf-8")
            file_hash = sha256(raw.encode("utf-8")).hexdigest()
            if file_hash in applied:
                continue
            for statement in raw.split("--> statement-breakpoint"):
                stmt = statement.strip()
                if not stmt:
                    continue
                if _is_pragma_statement(stmt):
                    conn.commit()
                conn.execute(stmt)
            conn.execute(
                'INSERT INTO "__drizzle_migrations" (hash, created_at) VALUES (?, ?)',
                (file_hash, int(time.time() * 1000)),
            )
            conn.commit()
            applied.add(file_hash)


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
