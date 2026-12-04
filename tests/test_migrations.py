"""Pre-migration backup and rollback tests for SQLite schema upgrades."""

import sqlite3

import pytest
from fastapi.testclient import TestClient

from polygate.backup import BackupError, load_manifest, restore_backup
from polygate.migrations import prepare_schema_upgrade
from polygate.schema import SCHEMA_VERSIONS, schema_versions_for_path
from polygate.server import create_app


def _create_v1_database(path):
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE schema_migrations (
                component TEXT PRIMARY KEY,
                version INTEGER NOT NULL,
                applied_at REAL NOT NULL,
                description TEXT NOT NULL
            );
            CREATE TABLE requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                req_id TEXT NOT NULL UNIQUE,
                ts REAL NOT NULL,
                endpoint TEXT NOT NULL,
                model TEXT NOT NULL,
                provider TEXT,
                key_label TEXT,
                status TEXT NOT NULL,
                status_code INTEGER,
                latency_ms REAL DEFAULT 0,
                request_json TEXT,
                response_json TEXT,
                error TEXT
            );
            CREATE TABLE costs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                key_label TEXT NOT NULL,
                model TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                cost REAL NOT NULL DEFAULT 0,
                client TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE budget_periods (
                client TEXT NOT NULL,
                period_start REAL NOT NULL,
                baseline_cost REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(client, period_start)
            );
            CREATE TABLE budget_leases (
                id TEXT PRIMARY KEY,
                client TEXT NOT NULL,
                period_start REAL NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                reserved_cost REAL NOT NULL DEFAULT 0,
                actual_cost REAL,
                state TEXT NOT NULL
            );
            CREATE TABLE calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                model TEXT NOT NULL,
                provider TEXT NOT NULL,
                status TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                latency_ms REAL NOT NULL DEFAULT 0
            );
            """
        )
        for component in SCHEMA_VERSIONS:
            conn.execute(
                "INSERT INTO schema_migrations(component,version,applied_at,description) VALUES(?,?,?,?)",
                (component, 1, 0.0, "v1 fixture"),
            )
        conn.execute(
            "INSERT INTO requests(req_id,ts,endpoint,model,status) VALUES(?,?,?,?,?)",
            ("req-legacy", 1.0, "/v1/chat/completions", "legacy-model", "ok"),
        )
        conn.execute(
            "INSERT INTO costs(ts,key_label,model,prompt_tokens,completion_tokens,cost,client) "
            "VALUES(?,?,?,?,?,?,?)",
            (1.0, "legacy-key", "legacy-model", 10, 2, 0.25, "legacy-client"),
        )
        conn.execute(
            "INSERT INTO budget_leases(id,client,period_start,created_at,expires_at,reserved_cost,actual_cost,state) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("lease-legacy", "legacy-client", 0.0, 1.0, 2.0, 0.25, 0.25, "settled"),
        )
        conn.commit()
    finally:
        conn.close()


def _app(db_path):
    return create_app(
        {
            "db_path": str(db_path),
            "health": {"enabled": False},
            "providers": {},
            "models": [],
        }
    )


def test_v1_upgrade_creates_verified_backup_and_can_roll_back(tmp_path):
    db_path = tmp_path / "polygate.db"
    _create_v1_database(db_path)

    with TestClient(_app(db_path)):
        pass

    upgraded = schema_versions_for_path(db_path)
    assert upgraded["request_log"]["version"] == 3
    assert upgraded["cost"]["version"] == 4
    assert upgraded["budget"]["version"] == 2

    conn = sqlite3.connect(db_path)
    try:
        request_columns = {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
        cost_columns = {row[1] for row in conn.execute("PRAGMA table_info(costs)")}
        budget_columns = {row[1] for row in conn.execute("PRAGMA table_info(budget_leases)")}
        assert "delivery_state" in request_columns
        assert "quota_key" in request_columns
        assert {
            "quota_key",
            "req_id",
            "logical_id",
            "lease_id",
            "cost_source",
            "pricing_revision",
            "cached_prompt_tokens",
            "billing_units_json",
        } <= cost_columns
        assert {"logical_id", "settled_at", "settlement_source"} <= budget_columns
        assert conn.execute("SELECT cost_source FROM costs WHERE id=1").fetchone()[0] == "legacy_unlinked"
        assert conn.execute("SELECT quota_key FROM costs WHERE id=1").fetchone()[0] == "legacy-client"
        assert conn.execute("SELECT delivery_state FROM requests WHERE id=1").fetchone()[0] == "legacy_unknown"
    finally:
        conn.close()

    backups = list((tmp_path / "backups" / "schema-upgrades").iterdir())
    assert len(backups) == 1
    manifest, _, _ = load_manifest(backups[0])
    assert manifest["schema_versions"]["request_log"]["version"] == 1

    restore_backup(backups[0], db_path, force=True)
    restored = schema_versions_for_path(db_path)
    assert restored["request_log"]["version"] == 1
    assert restored["cost"]["version"] == 1
    assert restored["budget"]["version"] == 1
    conn = sqlite3.connect(db_path)
    try:
        assert "delivery_state" not in {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
        assert conn.execute("SELECT req_id FROM requests WHERE id=1").fetchone()[0] == "req-legacy"
        assert conn.execute("SELECT cost FROM costs WHERE id=1").fetchone()[0] == pytest.approx(0.25)
    finally:
        conn.close()


def test_failed_pre_upgrade_backup_does_not_touch_schema(tmp_path, monkeypatch):
    db_path = tmp_path / "polygate.db"
    _create_v1_database(db_path)

    def fail_backup(*args, **kwargs):
        raise BackupError("disk unavailable")

    monkeypatch.setattr("polygate.migrations.create_backup", fail_backup)
    with pytest.raises(RuntimeError, match="pre-upgrade backup failed"):
        _app(db_path)

    versions = schema_versions_for_path(db_path)
    assert versions["request_log"]["version"] == 1
    conn = sqlite3.connect(db_path)
    try:
        assert "delivery_state" not in {row[1] for row in conn.execute("PRAGMA table_info(requests)")}
    finally:
        conn.close()


def test_current_schema_does_not_create_repeated_upgrade_backups(tmp_path):
    db_path = tmp_path / "polygate.db"
    first = prepare_schema_upgrade(db_path)
    assert first is None

    with TestClient(_app(db_path)):
        pass
    assert prepare_schema_upgrade(db_path) is None
    assert not (tmp_path / "backups" / "schema-upgrades").exists()
