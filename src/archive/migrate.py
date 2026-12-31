"""Create the roles and apply new migrations. Runs as the database owner, then exits."""
from __future__ import annotations

import os
from pathlib import Path

import psycopg
from psycopg import sql

MIGRATIONS = Path(__file__).parent / "migrations"


def run(dsn: str, passwords: dict[str, str]) -> list[str]:
    applied: list[str] = []
    with psycopg.connect(dsn) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(727401)")
        for role in ("archive_ingest", "archive_app", "archive_filter", "archive_public", "archive_embed",
                     "archive_tagger"):
            if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
                conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        for role, password in passwords.items():
            conn.execute(
                sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(password))
            )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migration"
            " (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {r[0] for r in conn.execute("SELECT name FROM schema_migration")}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            if path.name not in done:
                conn.execute(path.read_text())
                conn.execute("INSERT INTO schema_migration (name) VALUES (%s)", (path.name,))
                applied.append(path.name)
    return applied


if __name__ == "__main__":
    passwords = {"archive_ingest": os.environ["INGEST_PASSWORD"], "archive_filter": os.environ["FILTER_PASSWORD"],
                 "archive_app": os.environ["APP_PASSWORD"], "archive_public": os.environ["PUBLIC_PASSWORD"],
                 "archive_embed": os.environ["EMBED_PASSWORD"], "archive_tagger": os.environ["TAGGER_PASSWORD"]}
    print("applied:", run(os.environ["OWNER_DATABASE_URL"], passwords) or "nothing new")
