"""Small CLI for provisioning local PrintHive operator accounts."""

from __future__ import annotations

import argparse
import getpass
from pathlib import Path
from uuid import uuid4

from dotenv import load_dotenv

from backend.db import get_database_config, open_db
from backend.operator_api import _utc_iso, hash_password


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Create or update a PrintHive operator")
    parser.add_argument("username")
    parser.add_argument("display_name")
    parser.add_argument("--admin", action="store_true")
    args = parser.parse_args(argv)
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    try:
        database_url, auth_token = get_database_config()
    except RuntimeError as exc:
        parser.error(str(exc))
    password = getpass.getpass("Password: ")
    confirmation = getpass.getpass("Confirm password: ")
    if password != confirmation or len(password) < 10:
        parser.error("Passwords must match and contain at least 10 characters.")

    username = args.username.strip()
    display_name = args.display_name.strip()
    role = "admin" if args.admin else "operator"
    password_hash = hash_password(password)
    now_iso = _utc_iso()

    with open_db(database_url, auth_token=auth_token) as db:
        existing = db.execute(
            """SELECT member_id FROM member_identities
               WHERE provider = 'hive' AND subject = ?""",
            (username,),
        ).fetchone()
        if existing is None:
            member_id = str(uuid4())
            db.execute(
                """INSERT INTO members (id, created_at, updated_at)
                   VALUES (?, ?, ?)""",
                (member_id, now_iso, now_iso),
            )
            db.execute(
                """INSERT INTO member_identities
                       (provider, subject, member_id, display_name,
                        password_hash, role, organizer, active)
                   VALUES ('hive', ?, ?, ?, ?, ?, 1, 1)""",
                (username, member_id, display_name, password_hash, role),
            )
        else:
            db.execute(
                """UPDATE member_identities
                   SET display_name = ?,
                       password_hash = ?,
                       role = ?,
                       organizer = 1,
                       active = 1
                   WHERE provider = 'hive' AND subject = ?""",
                (display_name, password_hash, role, username),
            )
    print(f"Provisioned operator {username}.")


if __name__ == "__main__":
    main()
