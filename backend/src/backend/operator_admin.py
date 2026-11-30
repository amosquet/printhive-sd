"""Small CLI for provisioning local PrintHive operator accounts."""

from __future__ import annotations

import argparse
import getpass
import os

import psycopg

from backend.operator_api import hash_password


def main() -> None:
    parser = argparse.ArgumentParser(description="Create or update a PrintHive operator")
    parser.add_argument("username")
    parser.add_argument("display_name")
    parser.add_argument("--admin", action="store_true")
    args = parser.parse_args()
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        parser.error("Set DATABASE_URL first.")
    password = getpass.getpass("Password: ")
    confirmation = getpass.getpass("Confirm password: ")
    if password != confirmation or len(password) < 10:
        parser.error("Passwords must match and contain at least 10 characters.")
    with psycopg.connect(database_url) as db:
        db.execute(
            """INSERT INTO operators(username, display_name, password_hash, role)
               VALUES (%s, %s, %s, %s)
               ON CONFLICT (username) DO UPDATE SET
                   display_name = excluded.display_name,
                   password_hash = excluded.password_hash,
                   role = excluded.role,
                   active = TRUE""",
            (
                args.username.strip(),
                args.display_name.strip(),
                hash_password(password),
                "admin" if args.admin else "operator",
            ),
        )
    print(f"Provisioned operator {args.username}.")
