"""Schema registry compatibility tests."""

import sqlite3

import pytest

from polygate.schema import SCHEMA_VERSIONS, SchemaCompatibilityError, schema_versions
from polygate.store import UsageStore


def test_usage_store_registers_schema_version(tmp_path):
    path = tmp_path / "schema.db"
    store = UsageStore(str(path))
    store.close()

    conn = sqlite3.connect(path)
    try:
        versions = schema_versions(conn)
    finally:
        conn.close()
    assert versions["usage"]["version"] == SCHEMA_VERSIONS["usage"]


def test_newer_database_schema_is_rejected(tmp_path):
    path = tmp_path / "future.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE schema_migrations("
        "component TEXT PRIMARY KEY,version INTEGER NOT NULL,applied_at REAL NOT NULL,description TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO schema_migrations(component,version,applied_at,description) VALUES(?,?,?,?)",
        ("usage", SCHEMA_VERSIONS["usage"] + 1, 0.0, "future"),
    )
    conn.commit()
    conn.close()

    with pytest.raises(SchemaCompatibilityError, match="upgrade polygate"):
        UsageStore(str(path))
