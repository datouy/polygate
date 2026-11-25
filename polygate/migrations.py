"""Guarded schema-upgrade preparation for SQLite databases.

An automatic backup is created and verified before any persistent store can
alter an existing database. If the snapshot or its integrity check fails, the
caller must refuse to start instead of migrating without a rollback point.
"""

from __future__ import annotations

import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from .backup import BackupError, create_backup, load_manifest
from .schema import SCHEMA_VERSIONS, SchemaCompatibilityError, schema_versions_for_path


def _has_business_tables(path: Path) -> bool:
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name!='schema_migrations' LIMIT 1"
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def prepare_schema_upgrade(
    db_path: str | Path,
    *,
    backup_root: str | Path | None = None,
) -> dict[str, Any] | None:
    """Return a verified pre-upgrade snapshot when this database needs migration.

    ``None`` means the database is new, empty, or already at every supported
    schema version. A database with a newer component schema is rejected here,
    before any table or migration marker can be modified.
    """
    path = Path(db_path).expanduser().resolve()
    if not path.is_file() or path.stat().st_size == 0:
        return None

    try:
        versions = schema_versions_for_path(path)
        has_business_tables = _has_business_tables(path)
    except sqlite3.DatabaseError as exc:
        raise SchemaCompatibilityError(
            f"cannot inspect SQLite schema at {path}; refusing to modify the database"
        ) from exc

    pending: dict[str, dict[str, int]] = {}
    for component, target in SCHEMA_VERSIONS.items():
        current = int((versions.get(component) or {}).get("version", 0))
        if current > target:
            raise SchemaCompatibilityError(
                f"database component '{component}' uses schema v{current}, "
                f"but this application only supports v{target}; upgrade polygate before opening it"
            )
        if current < target:
            pending[component] = {"from": current, "to": target}

    if not pending or (not versions and not has_business_tables):
        return None

    configured_root = os.environ.get("POLYGATE_MIGRATION_BACKUP_DIR", "").strip()
    root = Path(backup_root or configured_root) if (backup_root or configured_root) else path.parent / "backups"
    root = root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    destination = root / "schema-upgrades" / f"{path.stem}-{stamp}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        create_backup(path, destination, allow_unversioned=not bool(versions))
        manifest, _, _ = load_manifest(destination)
    except BackupError as exc:
        raise RuntimeError(
            f"schema upgrade refused because the pre-upgrade backup failed: {exc}"
        ) from exc

    return {
        "required": True,
        "verified": True,
        "backup_dir": str(destination),
        "created_at": manifest.get("created_at"),
        "previous_versions": versions,
        "pending": pending,
    }
