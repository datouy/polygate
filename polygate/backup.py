"""Online SQLite backup and guarded restore commands.

Use SQLite's backup API rather than copying a live WAL database. The restore
command validates the snapshot, takes a pre-restore safety snapshot, verifies no
database writer is active, and replaces the database atomically.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .schema import schema_versions

FORMAT_VERSION = 1
MANIFEST_NAME = "manifest.json"
DATABASE_NAME = "polygate.db"
MASTER_KEY_NAME = "master-key"


class BackupError(RuntimeError):
    """A backup or restore safety check failed."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _fsync(path: Path) -> None:
    """Best-effort durable flush for the enclosing filesystem."""
    try:
        with path.open("rb") as handle:
            os.fsync(handle.fileno())
    except OSError:
        pass


def _sqlite_uri(path: Path, mode: str) -> str:
    return f"{path.resolve().as_uri()}?mode={mode}"


def _integrity_check(conn: sqlite3.Connection) -> str:
    row = conn.execute("PRAGMA integrity_check").fetchone()
    result = str(row[0] if row else "unknown")
    if result.lower() != "ok":
        raise BackupError(f"SQLite integrity_check failed: {result[:500]}")
    return result


def _checkpoint_close(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.DatabaseError:
        pass
    conn.close()


def _default_master_key_path(db_path: Path) -> Path:
    configured = os.environ.get("POLYGATE_MASTER_KEY_FILE", "").strip()
    if configured:
        return Path(configured).expanduser()
    return db_path.with_name(f"{db_path.name}.master-key")


def _master_key_source(db_path: Path, explicit: str | Path | None) -> Path | None:
    if explicit is not None:
        candidate = Path(explicit).expanduser()
        if not candidate.is_file():
            raise BackupError(f"master key file not found: {candidate}")
        return candidate
    candidate = _default_master_key_path(db_path)
    return candidate if candidate.is_file() else None


def create_backup(
    db_path: str | Path,
    output_dir: str | Path,
    *,
    include_master_key: bool = False,
    master_key_source: str | Path | None = None,
    allow_unversioned: bool = False,
) -> dict[str, Any]:
    """Create a consistent SQLite snapshot and checksummed manifest."""
    source_path = Path(db_path).expanduser().resolve()
    if not source_path.is_file():
        raise BackupError(f"database not found: {source_path}")
    backup_dir = Path(output_dir).expanduser().resolve()
    if backup_dir.exists():
        if not backup_dir.is_dir():
            raise BackupError(f"backup output exists and is not a directory: {backup_dir}")
        if any(backup_dir.iterdir()):
            raise BackupError(f"backup output directory is not empty: {backup_dir}")
    else:
        backup_dir.mkdir(parents=True)

    database_path = backup_dir / DATABASE_NAME
    temp_path = backup_dir / f".{DATABASE_NAME}.{os.getpid()}.tmp"
    source: sqlite3.Connection | None = None
    destination: sqlite3.Connection | None = None
    try:
        source = sqlite3.connect(_sqlite_uri(source_path, "ro"), uri=True, timeout=10.0)
        source.execute("PRAGMA query_only=ON")
        destination = sqlite3.connect(temp_path)
        source.backup(destination)
        _integrity_check(destination)
        versions = schema_versions(destination)
        if not versions and not allow_unversioned:
            raise BackupError("database has no schema_migrations; start polygate once before backing up")
        _checkpoint_close(destination)
        destination = None
        source.close()
        source = None
        os.replace(temp_path, database_path)
        _fsync(database_path)

        key_record: dict[str, Any] | None = None
        if include_master_key:
            key_path = _master_key_source(source_path, master_key_source)
            if key_path is not None:
                key_bytes = key_path.read_bytes()
            else:
                configured_key = os.environ.get("POLYGATE_MASTER_KEY", "").strip()
                key_bytes = (configured_key + "\n").encode("utf-8") if configured_key else b""
            if not key_bytes:
                raise BackupError(
                    "master key inclusion requested, but the key file and POLYGATE_MASTER_KEY are unavailable"
                )
            key_dest = backup_dir / MASTER_KEY_NAME
            key_dest.write_bytes(key_bytes)
            try:
                key_dest.chmod(0o600)
            except OSError:
                pass
            _fsync(key_dest)
            key_record = {"file": MASTER_KEY_NAME, "sha256": _sha256(key_dest), "size": key_dest.stat().st_size}

        manifest = {
            "format_version": FORMAT_VERSION,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "created_at_ts": time.time(),
            "app_version": __version__,
            "database": {
                "file": DATABASE_NAME,
                "size": database_path.stat().st_size,
                "sha256": _sha256(database_path),
                "integrity": "ok",
            },
            "schema_versions": versions,
            "master_key": key_record,
        }
        manifest_path = backup_dir / MANIFEST_NAME
        manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        manifest_path.write_bytes(manifest_bytes)
        _fsync(manifest_path)
        manifest["manifest_sha256"] = _sha256_bytes(manifest_bytes)
        return manifest
    except Exception:
        if source is not None:
            source.close()
        if destination is not None:
            destination.close()
        shutil.rmtree(backup_dir, ignore_errors=True)
        raise


def load_manifest(backup_dir: str | Path, *, verify_checksum: bool = True) -> tuple[dict[str, Any], Path, Path]:
    """Load and validate a backup manifest and SQLite snapshot."""
    root = Path(backup_dir).expanduser().resolve()
    manifest_path = root / MANIFEST_NAME
    if not manifest_path.is_file():
        raise BackupError(f"manifest not found: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise BackupError(f"invalid backup manifest: {exc}") from exc
    if not isinstance(manifest, dict) or int(manifest.get("format_version", 0)) != FORMAT_VERSION:
        raise BackupError("unsupported backup manifest format")
    database_record = manifest.get("database")
    if not isinstance(database_record, dict) or database_record.get("file") != DATABASE_NAME:
        raise BackupError("backup manifest does not reference a valid database file")
    database_path = root / DATABASE_NAME
    if not database_path.is_file():
        raise BackupError(f"backup database not found: {database_path}")
    if verify_checksum:
        actual = _sha256(database_path)
        expected = str(database_record.get("sha256") or "")
        if not expected or actual != expected:
            raise BackupError("backup database checksum mismatch")

    conn = sqlite3.connect(_sqlite_uri(database_path, "ro"), uri=True)
    try:
        conn.execute("PRAGMA query_only=ON")
        _integrity_check(conn)
        versions = schema_versions(conn)
    finally:
        conn.close()
    expected_versions = manifest.get("schema_versions")
    if not isinstance(expected_versions, dict) or versions != expected_versions:
        raise BackupError("backup schema version metadata does not match the database")

    key_record = manifest.get("master_key")
    if key_record is not None:
        if not isinstance(key_record, dict) or key_record.get("file") != MASTER_KEY_NAME:
            raise BackupError("backup manifest contains an invalid master key reference")
        key_path = root / MASTER_KEY_NAME
        if not key_path.is_file() or (verify_checksum and _sha256(key_path) != key_record.get("sha256")):
            raise BackupError("backup master key is missing or failed its checksum")
    return manifest, database_path, root


def _copy_snapshot_to(source: Path, destination: Path) -> None:
    """Materialize a clean database file through SQLite's backup API."""
    src: sqlite3.Connection | None = None
    dst: sqlite3.Connection | None = None
    try:
        src = sqlite3.connect(_sqlite_uri(source, "ro"), uri=True)
        src.execute("PRAGMA query_only=ON")
        dst = sqlite3.connect(destination)
        src.backup(dst)
        _integrity_check(dst)
        _checkpoint_close(dst)
        dst = None
        src.close()
        src = None
        _fsync(destination)
    finally:
        if src is not None:
            src.close()
        if dst is not None:
            dst.close()


def _assert_no_writer(target: Path) -> None:
    if not target.exists():
        return
    conn = sqlite3.connect(str(target), timeout=1.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=1000")
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError as exc:
        raise BackupError("target database is active; stop the polygate service before restoring") from exc
    finally:
        conn.close()


def _remove_sidecars(target: Path) -> None:
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(target) + suffix)
        try:
            sidecar.unlink()
        except FileNotFoundError:
            pass


def restore_backup(
    backup_dir: str | Path,
    db_path: str | Path,
    *,
    force: bool = False,
    restore_master_key: bool = False,
    master_key_target: str | Path | None = None,
) -> dict[str, Any]:
    """Validate and atomically restore a backup after the service is stopped."""
    if not force:
        raise BackupError("restore requires force=True after confirming the service is stopped")
    manifest, snapshot_path, root = load_manifest(backup_dir)
    target = Path(db_path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)

    restores_key = bool(restore_master_key and manifest.get("master_key"))
    key_source = root / MASTER_KEY_NAME if restores_key else None
    key_target = (
        Path(master_key_target).expanduser().resolve() if master_key_target else _default_master_key_path(target)
    )
    if restores_key and key_target.exists():
        # A mismatch here would make the restored credentials unreadable. Keep
        # the existing key unchanged unless the operator explicitly targets it.
        if _sha256(key_target) != _sha256(key_source):
            raise BackupError(
                f"master key already exists with different content: {key_target}; move it aside or choose --master-key-file"
            )

    safety_root: Path | None = None
    if target.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        safety_root = target.parent / f"{target.stem}.pre-restore-{stamp}"
        create_backup(target, safety_root, include_master_key=False)

    _assert_no_writer(target)
    temp = target.parent / f".{target.name}.restore-{os.getpid()}.tmp"
    try:
        _copy_snapshot_to(snapshot_path, temp)
        _assert_no_writer(target)
        _remove_sidecars(target)
        os.replace(temp, target)
        _fsync(target)
        _remove_sidecars(target)
        if restores_key and key_source is not None:
            key_temp = key_target.with_name(f".{key_target.name}.restore-{os.getpid()}.tmp")
            key_temp.write_bytes(key_source.read_bytes())
            try:
                key_temp.chmod(0o600)
            except OSError:
                pass
            os.replace(key_temp, key_target)
            _fsync(key_target)
        conn = sqlite3.connect(_sqlite_uri(target, "ro"), uri=True)
        try:
            conn.execute("PRAGMA query_only=ON")
            _integrity_check(conn)
            restored_versions = schema_versions(conn)
        finally:
            conn.close()
        return {
            "restored": str(target),
            "backup_created_at": manifest.get("created_at"),
            "schema_versions": restored_versions,
            "safety_backup": str(safety_root) if safety_root else None,
            "master_key_restored": restores_key,
        }
    except Exception:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass
        raise


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m polygate.backup", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create", help="create an online SQLite backup")
    create.add_argument("--db", required=True, help="path to polygate SQLite database")
    create.add_argument("--output", required=True, help="new or empty backup directory")
    create.add_argument("--include-master-key", action="store_true", help="include the encryption key file")
    create.add_argument("--master-key-file", help="explicit source key file for --include-master-key")

    restore = commands.add_parser("restore", help="restore a validated backup")
    restore.add_argument("--backup", required=True, help="backup directory containing manifest.json")
    restore.add_argument("--db", required=True, help="target polygate SQLite database")
    restore.add_argument("--force", action="store_true", help="confirm that the polygate service is stopped")
    restore.add_argument("--restore-master-key", action="store_true", help="restore the included master key")
    restore.add_argument("--master-key-file", help="explicit destination key file")

    inspect = commands.add_parser("verify", help="verify a backup without modifying data")
    inspect.add_argument("--backup", required=True, help="backup directory containing manifest.json")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "create":
            result = create_backup(
                args.db,
                args.output,
                include_master_key=args.include_master_key,
                master_key_source=args.master_key_file,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif args.command == "restore":
            result = restore_backup(
                args.backup,
                args.db,
                force=args.force,
                restore_master_key=args.restore_master_key,
                master_key_target=args.master_key_file,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            manifest, database_path, _ = load_manifest(args.backup)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "database": str(database_path),
                        "created_at": manifest.get("created_at"),
                        "schema_versions": manifest.get("schema_versions"),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        return 0
    except BackupError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
