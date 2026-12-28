"""Ordered, append-only schema changes; the caller owns the transaction."""

import sqlite3

from app.migrations.v001_legacy_schema import upgrade as legacy_schema
from app.migrations.v002_generation_recovery import upgrade as generation_recovery


# Append numbered modules here; never rewrite a released migration. Each
# upgrade uses connection.execute(), without commits or executescript().
MIGRATIONS = (
    (1, "legacy_schema", legacy_schema),
    (2, "generation_recovery", generation_recovery),
)


def apply_migrations(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    applied = connection.execute(
        "SELECT version, name FROM schema_migrations ORDER BY version"
    ).fetchall()
    expected = [(version, name) for version, name, _ in MIGRATIONS]
    if applied != expected[:len(applied)]:
        raise RuntimeError("Unsupported or inconsistent database migration history.")

    for version, name, upgrade in MIGRATIONS[len(applied):]:
        upgrade(connection)
        connection.execute(
            "INSERT INTO schema_migrations (version, name) VALUES (?, ?)",
            (version, name),
        )
