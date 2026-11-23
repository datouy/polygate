"""SQLite backup consistency, validation and restore tests."""

import json

import pytest

from polygate.backup import BackupError, create_backup, load_manifest, restore_backup
from polygate.configstore import ConfigStore
from polygate.virtualkeys import VirtualKeyStore


def test_online_backup_and_restore_preserves_configuration_and_keys(tmp_path):
    db_path = tmp_path / "polygate.db"
    backup_dir = tmp_path / "snapshot"

    config = ConfigStore(str(db_path))
    config.save({"pricing": {"stable-model": {"input": 1, "output": 2}}})
    config.close()
    keys = VirtualKeyStore(str(db_path))
    record, secret = keys.create(name="backup-team", workspace="finance", department="ops")
    keys.close()

    manifest = create_backup(db_path, backup_dir)
    assert manifest["database"]["integrity"] == "ok"
    assert manifest["master_key"] is None
    assert manifest["schema_versions"]["config"]["version"] >= 1
    assert manifest["schema_versions"]["virtual_keys"]["version"] >= 1

    mutated = ConfigStore(str(db_path))
    mutated.save({"pricing": {"changed-model": {"input": 9, "output": 9}}})
    mutated.close()
    keys = VirtualKeyStore(str(db_path))
    extra, _ = keys.create(name="post-backup-team", workspace="sales")
    keys.close()

    result = restore_backup(backup_dir, db_path, force=True)
    assert result["schema_versions"] == manifest["schema_versions"]
    assert result["safety_backup"]

    restored = ConfigStore(str(db_path))
    assert restored.load()["pricing"]["stable-model"]["input"] == 1
    restored.close()
    keys = VirtualKeyStore(str(db_path))
    records = {item.id: item for item in keys.list()}
    assert record.id in records
    assert records[record.id].workspace == "finance"
    assert extra.id not in records
    keys.close()
    assert secret.startswith("pg_")


def test_backup_checksum_tamper_is_rejected(tmp_path):
    db_path = tmp_path / "polygate.db"
    backup_dir = tmp_path / "snapshot"
    config = ConfigStore(str(db_path))
    config.save({"pricing": {}})
    config.close()
    create_backup(db_path, backup_dir)

    snapshot = backup_dir / "polygate.db"
    with snapshot.open("ab") as handle:
        handle.write(b"tamper")
    with pytest.raises(BackupError, match="checksum mismatch"):
        load_manifest(backup_dir)


def test_restore_requires_explicit_force(tmp_path):
    db_path = tmp_path / "polygate.db"
    backup_dir = tmp_path / "snapshot"
    config = ConfigStore(str(db_path))
    config.save({"pricing": {}})
    config.close()
    create_backup(db_path, backup_dir)
    with pytest.raises(BackupError, match="force=True"):
        restore_backup(backup_dir, db_path)


def test_backup_manifest_is_valid_json(tmp_path):
    db_path = tmp_path / "polygate.db"
    backup_dir = tmp_path / "snapshot"
    config = ConfigStore(str(db_path))
    config.close()
    create_backup(db_path, backup_dir)
    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["format_version"] == 1
    assert manifest["database"]["file"] == "polygate.db"


def test_master_key_can_be_included_and_restored_when_requested(tmp_path, monkeypatch):
    db_path = tmp_path / "polygate.db"
    backup_dir = tmp_path / "snapshot"
    config = ConfigStore(str(db_path))
    config.close()
    monkeypatch.setenv("POLYGATE_MASTER_KEY", "test-master-key-with-enough-entropy-123456")

    manifest = create_backup(db_path, backup_dir, include_master_key=True)
    assert manifest["master_key"]["file"] == "master-key"
    assert (backup_dir / "master-key").read_text(encoding="utf-8").strip() == "test-master-key-with-enough-entropy-123456"

    key_target = tmp_path / "restored-key"
    result = restore_backup(
        backup_dir,
        db_path,
        force=True,
        restore_master_key=True,
        master_key_target=key_target,
    )
    assert result["master_key_restored"] is True
    assert key_target.read_text(encoding="utf-8").strip() == "test-master-key-with-enough-entropy-123456"
