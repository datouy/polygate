"""配置覆盖存储（SQLite）。

管理面板里修改的配置存这里，**绝不写回 config.yaml**。
启动/热重载时：effective = merge(config.yaml, overrides)。
"""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import threading
import time

from .schema import SCHEMA_VERSIONS, ensure_schema_version

_SCHEMA = """
CREATE TABLE IF NOT EXISTS config_overrides (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS config_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    revision TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    data TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_config_history_ts ON config_history(ts);
"""


class ConfigStore:
    """配置覆盖的持久化。db_path 为空时退化为进程内存。"""

    def __init__(self, db_path: str | None = None, *, history_limit: int = 200):
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._memory: dict = {}
        self._history_limit = max(20, int(history_limit))
        if db_path:
            self._conn = sqlite3.connect(db_path, check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()
            ensure_schema_version(
                self._conn,
                "config",
                SCHEMA_VERSIONS["config"],
                "configuration overrides and rollback history",
            )

    def load(self) -> dict:
        with self._lock:
            if self._conn is None:
                return copy.deepcopy(self._memory)
            row = self._conn.execute("SELECT data FROM config_overrides WHERE id=1").fetchone()
        if not row:
            return {}
        try:
            return json.loads(row[0]) or {}
        except Exception:
            return {}

    def save(self, overrides: dict) -> None:
        with self._lock:
            if self._conn is None:
                self._memory = copy.deepcopy(overrides)
                return
            self._conn.execute(
                "INSERT INTO config_overrides(id, data) VALUES(1, ?) "
                "ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (json.dumps(overrides, ensure_ascii=False),),
            )
            self._conn.commit()

    @staticmethod
    def _revision_of(data: dict) -> str:
        encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def save_if_revision(self, overrides: dict, expected: str) -> bool:
        """Persist only if the caller still holds the same revision."""
        with self._lock:
            if self._conn is None:
                current = copy.deepcopy(self._memory)
            else:
                row = self._conn.execute("SELECT data FROM config_overrides WHERE id=1").fetchone()
                try:
                    current = (json.loads(row[0]) or {}) if row else {}
                except Exception:
                    current = {}
            if self._revision_of(current) != expected:
                return False
            if self._conn is None:
                self._memory = copy.deepcopy(overrides)
            else:
                self._conn.execute(
                    "INSERT INTO config_overrides(id, data) VALUES(1, ?) "
                    "ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                    (json.dumps(overrides, ensure_ascii=False),),
                )
                self._conn.commit()
            return True

    def revision(self) -> str:
        return self._revision_of(self.load())

    def record_version(self, revision: str, actor: str, action: str, data: dict, note: str = "") -> int:
        with self._lock:
            if self._conn is None:
                return 0
            previous = self._conn.execute(
                "SELECT id,revision,action FROM config_history ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if previous and previous[1] == revision and previous[2] == action:
                return int(previous[0])
            cursor = self._conn.execute(
                "INSERT INTO config_history(ts,revision,actor,action,data,note) VALUES(?,?,?,?,?,?)",
                (time.time(), revision, actor or "unknown", action, json.dumps(data, ensure_ascii=False), note),
            )
            version_id = int(cursor.lastrowid)
            if version_id > self._history_limit:
                self._conn.execute(
                    "DELETE FROM config_history WHERE id<=?",
                    (version_id - self._history_limit,),
                )
            self._conn.commit()
            return version_id

    def history(self, limit: int = 50) -> list[dict]:
        with self._lock:
            if self._conn is None:
                return []
            rows = self._conn.execute(
                "SELECT id,ts,revision,actor,action,note FROM config_history ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [
            {"id": r[0], "ts": r[1], "revision": r[2], "actor": r[3], "action": r[4], "note": r[5]}
            for r in rows
        ]

    def get_version(self, version_id: int) -> dict | None:
        with self._lock:
            if self._conn is None:
                return None
            row = self._conn.execute(
                "SELECT id,ts,revision,actor,action,note,data FROM config_history WHERE id=?",
                (int(version_id),),
            ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row[6]) or {}
        except Exception:
            data = {}
        return {
            "id": row[0], "ts": row[1], "revision": row[2], "actor": row[3],
            "action": row[4], "note": row[5], "data": data,
        }

    def version_data(self, limit: int | None = None) -> list[dict]:
        """Return retained version payloads, newest first, for secret retention."""
        with self._lock:
            if self._conn is None:
                return []
            rows = self._conn.execute(
                "SELECT id,revision,actor,action,note,data FROM config_history ORDER BY id DESC LIMIT ?",
                (int(limit or self._history_limit),),
            ).fetchall()
        result: list[dict] = []
        for row in rows:
            try:
                data = json.loads(row[5]) or {}
            except Exception:
                data = {}
            result.append({
                "id": row[0], "revision": row[1], "actor": row[2],
                "action": row[3], "note": row[4], "data": data,
            })
        return result

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


def merge_config(base: dict, overrides: dict) -> dict:
    """把 overrides 叠加到 base 上，返回新字典（不修改 base）。"""
    result = copy.deepcopy(base or {})
    if not overrides:
        return result

    ov_providers = overrides.get("providers") or {}
    if isinstance(ov_providers, dict) and ov_providers:
        providers = result.setdefault("providers", {})
        for name, patch in ov_providers.items():
            if not isinstance(patch, dict):
                continue
            prov = providers.setdefault(name, {})
            prov.update(patch)

    ov_models = overrides.get("models") or []
    if isinstance(ov_models, list) and ov_models:
        models = result.setdefault("models", [])
        by_name = {m.get("name"): m for m in models if isinstance(m, dict)}
        for m in ov_models:
            if not isinstance(m, dict) or not m.get("name"):
                continue
            if m["name"] in by_name:
                by_name[m["name"]].update(m)
            else:
                models.append(copy.deepcopy(m))

    # 运营治理类配置也支持面板热改：虚拟 Key / 告警 / 健康 / 定价 / 开关。
    # client_keys 为全量替换（增删改语义明确，避免合并残留已删除的 Key）。
    ov_auth = overrides.get("auth")
    if isinstance(ov_auth, dict):
        auth = result.setdefault("auth", {})
        for k, v in ov_auth.items():
            auth[k] = copy.deepcopy(v)

    for section in (
        "alerting",
        "health",
        "pricing",
        "budget",
        "redis",
        "routing",
        "privacy",
    ):
        if section in overrides and isinstance(overrides[section], dict):
            merged = result.setdefault(section, {})
            if isinstance(merged, dict):
                merged.update(copy.deepcopy(overrides[section]))
            else:
                result[section] = copy.deepcopy(overrides[section])

    for flag in ("stream_include_usage", "log_retention_days"):
        if flag in overrides:
            result[flag] = copy.deepcopy(overrides[flag])
    return result
