"""SQLite schema versions shared by all persistent stores.

Each storage component owns its tables but the same database file is used by
the gateway. A small registry makes upgrades auditable and prevents an older
binary from opening a database that was already upgraded by a newer release.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

SCHEMA_VERSIONS: dict[str, int] = {
    "usage": 1,
    "request_log": 3,
    "cost": 2,
    "budget": 2,
    "compatibility": 1,
    "config": 1,
    "virtual_keys": 1,
    "secrets": 1,
    "governance": 1,
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    component TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    applied_at REAL NOT NULL,
    description TEXT NOT NULL DEFAULT ''
);
"""


class SchemaCompatibilityError(RuntimeError):
    """The database requires a newer application version."""


def ensure_schema_version(
    conn: sqlite3.Connection,
    component: str,
    version: int,
    description: str,
) -> None:
    """Register a component schema and reject incompatible database versions."""
    component = str(component or "").strip()
    if not component:
        raise ValueError("schema component is required")
    version = int(version)
    if version < 1:
        raise ValueError("schema version must be positive")
    conn.execute(_SCHEMA)
    row = conn.execute(
        "SELECT version FROM schema_migrations WHERE component=?",
        (component,),
    ).fetchone()
    current = int(row[0]) if row else 0
    if current > version:
        raise SchemaCompatibilityError(
            f"database component '{component}' uses schema v{current}, "
            f"but this application only supports v{version}; upgrade polygate before opening it"
        )
    if current < version:
        conn.execute(
            "INSERT INTO schema_migrations(component,version,applied_at,description) "
            "VALUES(?,?,?,?) ON CONFLICT(component) DO UPDATE SET "
            "version=excluded.version,applied_at=excluded.applied_at,description=excluded.description",
            (component, version, time.time(), str(description or "")[:500]),
        )
    conn.commit()


def schema_versions(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Return the registered component versions on an open connection."""
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'").fetchone()
    if not exists:
        return {}
    rows = conn.execute(
        "SELECT component,version,applied_at,description FROM schema_migrations ORDER BY component"
    ).fetchall()
    return {
        str(row[0]): {
            "version": int(row[1]),
            "applied_at": float(row[2]),
            "description": str(row[3] or ""),
        }
        for row in rows
    }


def schema_versions_for_path(db_path: str | Path) -> dict[str, dict[str, Any]]:
    """Read schema versions without creating or modifying the database."""
    path = Path(db_path).expanduser().resolve()
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        return schema_versions(conn)
    finally:
        conn.close()
