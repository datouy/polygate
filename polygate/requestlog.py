"""请求日志与重放（SQLite 持久化）。"""

from __future__ import annotations

import copy
import json
import sqlite3
import threading
import time

from .db import BatchWriter
from .schema import SCHEMA_VERSIONS, ensure_schema_version

_SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    req_id TEXT NOT NULL UNIQUE,
    logical_id TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL,
    endpoint TEXT NOT NULL,
    model TEXT NOT NULL,
    provider TEXT,
    key_label TEXT,
    client TEXT NOT NULL DEFAULT '',
    quota_key TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    status_code INTEGER,
    latency_ms REAL DEFAULT 0,
    request_json TEXT,
    response_json TEXT,
    error TEXT,
    upstream_model TEXT,
    truncated INTEGER NOT NULL DEFAULT 0,
    delivery_state TEXT NOT NULL DEFAULT 'legacy_unknown'
);
CREATE INDEX IF NOT EXISTS idx_requests_ts ON requests(ts);
"""

_MAX_RESPONSE = 20_000
# 请求体落库上限：响应侧截断了，请求侧也必须有上限，
# 否则一个 500KB 的 prompt 会把日志库撑爆（实测可落盘 500061 字节）。
_MAX_REQUEST = 20_000


def _trim_request_structurally(request):
    """把超大请求体压缩成仍可解析的结构：只保留每个 message 的 content 前 N 字符。

    返回 None 表示无法安全压缩（交由调用方整体丢弃 + 标记 truncated）。
    """
    try:
        data = copy.deepcopy(request)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    budget = max(0, _MAX_REQUEST // 2)
    messages = data.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, str) and len(content) > budget:
                msg["content"] = content[:budget] + "…[truncated]"
        return data
    # 非 messages 结构（如 embeddings 的 input 数组）：按整体长度裁剪
    raw = json.dumps(data, ensure_ascii=False)
    if len(raw) <= _MAX_REQUEST:
        return data
    return None


def _encode_request(request) -> tuple[str | None, bool]:
    """把 request 编码成合法 JSON；超长时结构裁剪或整体丢弃，绝不切字符破坏 JSON。"""
    if request is None:
        return None, False
    try:
        text = json.dumps(request, ensure_ascii=False)
    except (TypeError, ValueError):
        return None, False
    if len(text) <= _MAX_REQUEST:
        return text, False

    trimmed = _trim_request_structurally(request)
    if trimmed is None:
        return None, True
    try:
        text2 = json.dumps(trimmed, ensure_ascii=False)
    except (TypeError, ValueError):
        return None, True
    if len(text2) <= _MAX_REQUEST:
        return text2, True
    return None, True



def _trim_response_structurally(response):
    """把超大响应压缩成仍可解析的结构：只保留 choices[0].message.content 前 N 字符。

    返回 None 表示无法安全压缩（交由调用方整体丢弃 + 标记 truncated）。
    """
    try:
        data = copy.deepcopy(response)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    choices = data.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        msg = choices[0].get("message")
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            budget = max(0, _MAX_RESPONSE // 2)
            if len(msg["content"]) > budget:
                msg["content"] = msg["content"][:budget] + "…[truncated]"
            return data
    return None


def _encode_response(response) -> tuple[str | None, bool]:
    """把 response 编码成合法 JSON；超长时结构裁剪或整体丢弃，绝不切字符破坏 JSON。"""
    if response is None:
        return None, False
    try:
        text = json.dumps(response, ensure_ascii=False)
    except (TypeError, ValueError):
        return None, False
    if len(text) <= _MAX_RESPONSE:
        return text, False

    trimmed = _trim_response_structurally(response)
    if trimmed is None:
        return None, True
    try:
        text2 = json.dumps(trimmed, ensure_ascii=False)
    except (TypeError, ValueError):
        return None, True
    if len(text2) <= _MAX_RESPONSE:
        return text2, True
    return None, True


class RequestLog:
    def __init__(self, db_path: str, writer: BatchWriter | None = None):
        self._writer = writer
        if writer is not None:
            self._conn = writer.conn
            self._lock = writer.lock
            writer.executescript(_SCHEMA)
        else:
            self._lock = threading.Lock()
            self._conn = sqlite3.connect(db_path, check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()
        self._migrate()
        ensure_schema_version(
            self._conn,
            "request_log",
            SCHEMA_VERSIONS["request_log"],
            "request log, attempt groups and replay bodies",
        )

    def _migrate(self) -> None:
        """为旧库补齐新增列与索引。"""
        with self._lock:
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(requests)")}
            if "upstream_model" not in cols:
                self._conn.execute("ALTER TABLE requests ADD COLUMN upstream_model TEXT")
            if "truncated" not in cols:
                self._conn.execute("ALTER TABLE requests ADD COLUMN truncated INTEGER NOT NULL DEFAULT 0")
            if "logical_id" not in cols:
                self._conn.execute("ALTER TABLE requests ADD COLUMN logical_id TEXT NOT NULL DEFAULT ''")
            if "client" not in cols:
                self._conn.execute("ALTER TABLE requests ADD COLUMN client TEXT NOT NULL DEFAULT ''")
            if "quota_key" not in cols:
                self._conn.execute(
                    "ALTER TABLE requests ADD COLUMN quota_key TEXT NOT NULL DEFAULT ''"
                )
            if "delivery_state" not in cols:
                self._conn.execute(
                    "ALTER TABLE requests ADD COLUMN delivery_state TEXT NOT NULL "
                    "DEFAULT 'legacy_unknown'"
                )
            # Older databases predate client/logical_id. Create these indexes
            # only after migrations have added their columns; executing them
            # in _SCHEMA would fail before _migrate runs.
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_requests_logical_id ON requests(logical_id)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_requests_client_ts ON requests(client, ts)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_requests_client_logical ON requests(client, logical_id)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_requests_quota_ts ON requests(quota_key, ts)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_requests_quota_logical ON requests(quota_key, logical_id)")
            # Older rows only had a display name. Preserve their historical
            # quota behavior while new managed keys use a stable ID.
            self._conn.execute("UPDATE requests SET quota_key=client WHERE quota_key=''")
            self._conn.commit()

    def log(
        self,
        *,
        req_id: str,
        endpoint: str,
        model: str,
        provider: str,
        key_label: str,
        status: str,
        status_code: int | None = 200,
        latency_ms: float = 0.0,
        request=None,
        response=None,
        error: str | None = None,
        upstream_model: str | None = None,
        client: str = "",
        quota_key: str = "",
        logical_id: str = "",
        delivery_state: str = "",
        ts: float | None = None,
    ) -> bool:
        req_json, req_truncated = _encode_request(request)
        resp_json, truncated = _encode_response(response)
        truncated = truncated or req_truncated
        sql = (
            "INSERT INTO requests(req_id,logical_id,ts,endpoint,model,provider,key_label,client,quota_key,status,"
            "status_code,latency_ms,request_json,response_json,error,upstream_model,truncated,"
            "delivery_state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        )
        params = (
            req_id, logical_id, float(ts if ts is not None else time.time()), endpoint, model, provider, key_label, client,
            quota_key or client, status,
            status_code, latency_ms, req_json, resp_json, error, upstream_model,
            int(truncated), delivery_state or "legacy_unknown",
        )
        if self._writer is not None:
            return self._writer.write_sync(sql, params)
        with self._lock:
            try:
                self._conn.execute(sql, params)
                self._conn.commit()
                return True
            except Exception:
                self._conn.rollback()
                return False

    def update_terminal(
        self,
        req_id: str,
        *,
        status: str,
        delivery_state: str,
        error: str | None = None,
        response=None,
        latency_ms: float | None = None,
    ) -> bool:
        """Correct a terminal outcome discovered after the initial log insert."""
        resp_json, _ = _encode_response(response)
        fields = ["status=?", "delivery_state=?"]
        params: list = [status, delivery_state]
        if error is not None:
            fields.append("error=?")
            params.append(error)
        if response is not None:
            fields.append("response_json=?")
            params.append(resp_json)
        if latency_ms is not None:
            fields.append("latency_ms=?")
            params.append(float(latency_ms))
        params.append(str(req_id))
        sql = "UPDATE requests SET " + ",".join(fields) + " WHERE req_id=?"
        if self._writer is not None:
            return self._writer.write_sync(sql, tuple(params))
        with self._lock:
            try:
                self._conn.execute(sql, tuple(params))
                self._conn.commit()
                return True
            except Exception:
                self._conn.rollback()
                return False

    def list(
        self,
        limit: int = 50,
        offset: int = 0,
        model: str | None = None,
        status: str | None = None,
        client: str | None = None,
        status_code: int | None = None,
        since: float | None = None,
    ) -> list[dict]:
        where: list[str] = []
        params: list = []
        if model:
            where.append("model = ?")
            params.append(model)
        if status:
            where.append("status = ?")
            params.append(status)
        if client:
            where.append("client = ?")
            params.append(client)
        if status_code is not None:
            where.append("status_code = ?")
            params.append(status_code)
        if since is not None:
            where.append("ts >= ?")
            params.append(since)
        sql = (
            "SELECT req_id,logical_id,ts,endpoint,model,provider,key_label,client,status,status_code,latency_ms,"
            "upstream_model,delivery_state "
            "FROM requests"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params += [limit, offset]
        if self._writer is not None:
            rows = self._writer.query(sql, tuple(params))
        else:
            with self._lock:
                rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [
            {
                "req_id": r[0],
                "logical_id": r[1],
                "ts": r[2],
                "endpoint": r[3],
                "model": r[4],
                "provider": r[5],
                "key": r[6],
                "client": r[7],
                "status": r[8],
                "status_code": r[9],
                "latency_ms": r[10],
                "upstream_model": r[11],
                "delivery_state": r[12],
            }
            for r in rows
        ]

    def get(self, req_id: str) -> dict | None:
        sql = (
            "SELECT req_id,logical_id,ts,endpoint,model,provider,key_label,client,status,status_code,latency_ms,"
            "request_json,response_json,error,upstream_model,truncated,delivery_state "
            "FROM requests WHERE req_id=?"
        )
        if self._writer is not None:
            row = self._writer.query_one(sql, (req_id,))
        else:
            with self._lock:
                row = self._conn.execute(sql, (req_id,)).fetchone()
        if not row:
            return None
        return {
            "req_id": row[0],
            "logical_id": row[1],
            "ts": row[2],
            "endpoint": row[3],
            "model": row[4],
            "provider": row[5],
            "key": row[6],
            "client": row[7],
            "status": row[8],
            "status_code": row[9],
            "latency_ms": row[10],
            "request": json.loads(row[11]) if row[11] else None,
            "response": json.loads(row[12]) if row[12] else None,
            "error": row[13],
            "upstream_model": row[14],
            "truncated": bool(row[15]),
            "delivery_state": row[16],
        }

    @staticmethod
    def _group_id_expr() -> str:
        return "CASE WHEN logical_id != '' THEN logical_id ELSE req_id END"

    @staticmethod
    def _attempt_row(row: tuple) -> dict:
        return {
            "req_id": row[0],
            "logical_id": row[1],
            "ts": row[2],
            "endpoint": row[3],
            "model": row[4],
            "provider": row[5],
            "key": row[6],
            "client": row[7],
            "status": row[8],
            "status_code": row[9],
            "latency_ms": row[10],
            "upstream_model": row[11],
            "error": row[12],
            "delivery_state": row[13],
        }

    @staticmethod
    def _group_summary(attempts: list[dict]) -> dict:
        first = attempts[0]
        final = attempts[-1]
        return {
            "group_id": first.get("logical_id") or first["req_id"],
            "logical_id": first.get("logical_id", ""),
            "req_id": final["req_id"],
            "ts": first["ts"],
            "finished_at": final["ts"],
            "endpoint": first.get("endpoint", ""),
            "model": first.get("model", ""),
            "client": first.get("client", ""),
            "provider": final.get("provider") or "",
            "status": final.get("status"),
            "status_code": final.get("status_code"),
            "latency_ms": round(sum(float(item.get("latency_ms") or 0) for item in attempts), 3),
            "attempt_count": len(attempts),
            "providers": list(dict.fromkeys(
                item["provider"] for item in attempts if item.get("provider")
            )),
            "attempts": attempts,
        }

    def groups(
        self,
        limit: int = 50,
        offset: int = 0,
        model: str | None = None,
        status: str | None = None,
        client: str | None = None,
    ) -> list[dict]:
        """List logical requests and all of their provider/key attempts."""
        group_expr = self._group_id_expr()
        where: list[str] = []
        params: list = []
        if model:
            where.append("model = ?")
            params.append(model)
        if client:
            where.append("client = ?")
            params.append(client)
        where_sql = " WHERE " + " AND ".join(where) if where else ""
        sql = (
            f"WITH grouped AS (SELECT {group_expr} AS group_id, MAX(id) AS last_id "
            f"FROM requests{where_sql} GROUP BY group_id) "
            "SELECT grouped.group_id FROM grouped JOIN requests final ON final.id=grouped.last_id"
        )
        if status:
            sql += " WHERE final.status=?"
            params.append(status)
        sql += " ORDER BY grouped.last_id DESC LIMIT ? OFFSET ?"
        params += [limit, offset]
        if self._writer is not None:
            rows = self._writer.query(sql, tuple(params))
        else:
            with self._lock:
                rows = self._conn.execute(sql, tuple(params)).fetchall()
        group_ids = [str(row[0]) for row in rows]
        if not group_ids:
            return []
        placeholders = ",".join("?" for _ in group_ids)
        details_sql = (
            "SELECT req_id,logical_id,ts,endpoint,model,provider,key_label,client,status,status_code,"
            "latency_ms,upstream_model,error,delivery_state FROM requests "
            f"WHERE {group_expr} IN ({placeholders}) ORDER BY id ASC"
        )
        if self._writer is not None:
            detail_rows = self._writer.query(details_sql, tuple(group_ids))
        else:
            with self._lock:
                detail_rows = self._conn.execute(details_sql, tuple(group_ids)).fetchall()
        by_group: dict[str, list[dict]] = {group_id: [] for group_id in group_ids}
        for row in detail_rows:
            attempt = self._attempt_row(row)
            group_id = attempt.get("logical_id") or attempt["req_id"]
            by_group.setdefault(group_id, []).append(attempt)
        return [
            self._group_summary(by_group[group_id])
            for group_id in group_ids
            if by_group.get(group_id)
        ]

    def group(self, group_id: str) -> dict | None:
        """Return one logical request, its attempt chain, and replayable bodies."""
        group_expr = self._group_id_expr()
        sql = (
            "SELECT req_id,logical_id,ts,endpoint,model,provider,key_label,client,status,status_code,"
            "latency_ms,upstream_model,error,delivery_state,request_json,response_json,truncated FROM requests "
            f"WHERE {group_expr}=? ORDER BY id ASC"
        )
        if self._writer is not None:
            rows = self._writer.query(sql, (str(group_id),))
        else:
            with self._lock:
                rows = self._conn.execute(sql, (str(group_id),)).fetchall()
        if not rows:
            return None
        attempts: list[dict] = []
        for row in rows:
            attempt = self._attempt_row(row[:14])
            attempt["request"] = json.loads(row[14]) if row[14] else None
            attempt["response"] = json.loads(row[15]) if row[15] else None
            attempt["truncated"] = bool(row[16])
            attempts.append(attempt)
        result = self._group_summary(attempts)
        result["request"] = attempts[0].get("request")
        result["response"] = attempts[-1].get("response")
        result["truncated"] = any(item.get("truncated") for item in attempts)
        return result

    def count_requests(
        self,
        client: str | None = None,
        since: float | None = None,
        *,
        quota_key: str | None = None,
    ) -> int:
        """统计逻辑请求数（按 logical_id 去重，重试共享同一 logical_id 只算 1 次）。"""
        where = ["logical_id != ''"]
        params: list = []
        if quota_key:
            where.append("quota_key = ?")
            params.append(quota_key)
        elif client:
            where.append("client = ?")
            params.append(client)
        if since is not None:
            where.append("ts >= ?")
            params.append(since)
        sql = "SELECT COUNT(DISTINCT logical_id) FROM requests WHERE " + " AND ".join(where)
        if self._writer is not None:
            return int(self._writer.query_one(sql, tuple(params))[0])
        with self._lock:
            return int(self._conn.execute(sql, tuple(params)).fetchone()[0])

    def close(self) -> None:
        if self._writer is None:
            with self._lock:
                self._conn.close()
