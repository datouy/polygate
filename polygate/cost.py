"""按 Key / 模型成本记账。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time

from .db import BatchWriter
from .schema import SCHEMA_VERSIONS, ensure_schema_version

_SCHEMA = """
CREATE TABLE IF NOT EXISTS costs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    key_label TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL DEFAULT 0,
    client TEXT NOT NULL DEFAULT '',
    quota_key TEXT NOT NULL DEFAULT '',
    req_id TEXT NOT NULL DEFAULT '',
    logical_id TEXT NOT NULL DEFAULT '',
    lease_id TEXT NOT NULL DEFAULT '',
    cost_source TEXT NOT NULL DEFAULT 'legacy_unlinked',
    pricing_revision TEXT NOT NULL DEFAULT '',
    cached_prompt_tokens INTEGER NOT NULL DEFAULT 0,
    billing_units_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_costs_key ON costs(key_label);
CREATE INDEX IF NOT EXISTS idx_costs_ts ON costs(ts);
"""


PRICING_FIELDS = (
    "input",
    "output",
    "cached_input",
    "per_request",
    "per_image",
    "per_second",
    "per_character",
    "per_document",
)


def effective_pricing_entry(
    pricing: dict,
    model: str,
    route_pricing: dict | None = None,
) -> dict:
    """Merge model defaults with a selected route's price override."""
    base = pricing.get(model) or pricing.get("*") or {}
    merged = dict(base) if isinstance(base, dict) else {}
    if isinstance(route_pricing, dict):
        merged.update(route_pricing)
    return merged


def worst_case_pricing(
    pricing: dict,
    model: str,
    route_prices: list[dict] | None = None,
) -> dict:
    """Return a component-wise maximum price entry for budget reservation."""
    entries = [effective_pricing_entry(pricing, model)]
    entries.extend(price for price in (route_prices or []) if isinstance(price, dict))
    out: dict[str, float] = {}
    for entry in entries:
        for field in PRICING_FIELDS:
            try:
                value = float(entry.get(field, 0) or 0)
            except (TypeError, ValueError):
                value = 0.0
            out[field] = max(out.get(field, 0.0), value)
    return {model: out}


def compute_cost(
    prompt_tokens: int,
    completion_tokens: int,
    pricing: dict,
    model: str,
    *,
    route_pricing: dict | None = None,
    units: dict | None = None,
    cached_prompt_tokens: int = 0,
) -> float:
    """Compute token and non-token charges for one selected route."""
    p = pricing.get(model) or pricing.get("*")
    if isinstance(route_pricing, dict):
        p = {**(p if isinstance(p, dict) else {}), **route_pricing}
    if not isinstance(p, dict) or not p:
        return 0.0
    cached = min(max(0, int(cached_prompt_tokens)), max(0, int(prompt_tokens)))
    uncached = max(0, int(prompt_tokens) - cached)
    in_price = float(p.get("input", 0) or 0) / 1_000_000
    cached_in_price = float(p.get("cached_input", p.get("input", 0)) or 0) / 1_000_000
    out_price = float(p.get("output", 0) or 0) / 1_000_000
    unit_values = units or {}
    total = uncached * in_price + cached * cached_in_price + completion_tokens * out_price
    total += float(unit_values.get("requests", 0) or 0) * float(p.get("per_request", 0) or 0)
    total += float(unit_values.get("images", 0) or 0) * float(p.get("per_image", 0) or 0)
    total += float(unit_values.get("seconds", 0) or 0) * float(p.get("per_second", 0) or 0)
    total += float(unit_values.get("characters", 0) or 0) * float(p.get("per_character", 0) or 0)
    total += float(unit_values.get("documents", 0) or 0) * float(p.get("per_document", 0) or 0)
    return total


def pricing_revision(
    pricing: dict,
    model: str,
    route_pricing: dict | None = None,
) -> str:
    """Return a stable identifier for the pricing entry used by one charge."""
    entry = effective_pricing_entry(pricing, model, route_pricing)
    try:
        raw = json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    except (TypeError, ValueError):
        raw = repr(entry)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class CostTracker:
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
            "cost",
            SCHEMA_VERSIONS["cost"],
    "cost records linked to request attempts and budget leases",
        )

    def _migrate(self) -> None:
        """Add correlation columns without rewriting existing cost rows."""
        with self._lock:
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(costs)")}
            if "client" not in cols:
                self._conn.execute("ALTER TABLE costs ADD COLUMN client TEXT NOT NULL DEFAULT ''")
            if "quota_key" not in cols:
                self._conn.execute(
                    "ALTER TABLE costs ADD COLUMN quota_key TEXT NOT NULL DEFAULT ''"
                )
            for column in ("req_id", "logical_id", "lease_id", "pricing_revision"):
                if column not in cols:
                    self._conn.execute(
                        f"ALTER TABLE costs ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                    )
            if "cost_source" not in cols:
                self._conn.execute(
                    "ALTER TABLE costs ADD COLUMN cost_source TEXT NOT NULL "
                    "DEFAULT 'legacy_unlinked'"
                )
            if "cached_prompt_tokens" not in cols:
                self._conn.execute(
                    "ALTER TABLE costs ADD COLUMN cached_prompt_tokens INTEGER NOT NULL DEFAULT 0"
                )
            if "billing_units_json" not in cols:
                self._conn.execute(
                    "ALTER TABLE costs ADD COLUMN billing_units_json TEXT NOT NULL DEFAULT '{}'"
                )
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_costs_client_ts ON costs(client, ts)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_costs_req_id ON costs(req_id)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_costs_logical_id ON costs(logical_id)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_costs_lease_id ON costs(lease_id)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_costs_quota_ts ON costs(quota_key, ts)")
            self._conn.execute("UPDATE costs SET quota_key=client WHERE quota_key=''")
            self._conn.commit()

    def add(
        self, key_label: str, model: str, prompt: int, completion: int, cost: float,
        client: str = "", *, ts: float | None = None, req_id: str = "",
        logical_id: str = "", lease_id: str = "", cost_source: str = "actual",
        pricing_revision: str = "", cached_prompt_tokens: int = 0,
        billing_units: dict | None = None, quota_key: str = "",
    ) -> bool:
        source = cost_source if cost_source in {"actual", "estimated", "unreported_usage", "legacy_unlinked"} else "unreported_usage"
        sql = (
            "INSERT INTO costs(ts,key_label,model,prompt_tokens,completion_tokens,cost,client,quota_key,"
            "req_id,logical_id,lease_id,cost_source,pricing_revision,"
            "cached_prompt_tokens,billing_units_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        )
        params = (
            float(ts if ts is not None else time.time()), key_label, model, int(prompt),
            int(completion), float(cost), client or "", quota_key or client or "", req_id or "", logical_id or "",
            lease_id or "", source, pricing_revision or "", int(cached_prompt_tokens),
            json.dumps(billing_units or {}, ensure_ascii=False, separators=(",", ":")),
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

    def spend_since(
        self,
        client: str | None = None,
        since: float | None = None,
        *,
        quota_key: str | None = None,
    ) -> float:
        """统计某客户端自 since 以来的累计成本（预算检查用）。"""
        conds: list[str] = []
        params: list = []
        if quota_key:
            conds.append("quota_key = ?")
            params.append(quota_key)
        elif client:
            conds.append("client = ?")
            params.append(client)
        if since is not None:
            conds.append("ts >= ?")
            params.append(float(since))
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        sql = f"SELECT COALESCE(SUM(cost),0) FROM costs{where}"
        if self._writer is not None:
            row = self._writer.query_one(sql, tuple(params))
        else:
            with self._lock:
                row = self._conn.execute(sql, tuple(params)).fetchone()
        return float(row[0]) if row else 0.0

    def summary(self) -> dict:
        # The operational panel reports the recent billing window. Quota checks
        # use spend_since(), so this no longer scans the full lifetime table.
        since = time.time() - 30 * 86400
        by_key_sql = (
            "SELECT key_label, SUM(cost), SUM(prompt_tokens), SUM(completion_tokens), COUNT(*) "
            "FROM costs WHERE ts >= ? GROUP BY key_label ORDER BY SUM(cost) DESC"
        )
        by_model_sql = (
            "SELECT model, SUM(cost), SUM(prompt_tokens), SUM(completion_tokens), COUNT(*) "
            "FROM costs WHERE ts >= ? GROUP BY model ORDER BY SUM(cost) DESC"
        )
        total_sql = "SELECT COALESCE(SUM(cost),0) FROM costs WHERE ts >= ?"
        by_source_sql = (
            "SELECT cost_source, COUNT(*), COALESCE(SUM(cost),0) "
            "FROM costs WHERE ts >= ? GROUP BY cost_source ORDER BY cost_source"
        )
        by_client_sql = (
            "SELECT client, quota_key, SUM(cost), SUM(prompt_tokens), SUM(completion_tokens), COUNT(*) "
            "FROM costs WHERE ts >= ? GROUP BY client, quota_key ORDER BY SUM(cost) DESC"
        )
        params = (since,)
        if self._writer is not None:
            by_key = self._writer.query(by_key_sql, params)
            by_model = self._writer.query(by_model_sql, params)
            total = self._writer.query_one(total_sql, params)[0]
            by_client = self._writer.query(by_client_sql, params)
            by_source = self._writer.query(by_source_sql, params)
        else:
            with self._lock:
                by_key = self._conn.execute(by_key_sql, params).fetchall()
                by_model = self._conn.execute(by_model_sql, params).fetchall()
                total = self._conn.execute(total_sql, params).fetchone()[0]
                by_client = self._conn.execute(by_client_sql, params).fetchall()
                by_source = self._conn.execute(by_source_sql, params).fetchall()
        return {
            "scope": "rolling",
            "window_days": 30,
            "total": round(total, 6),
            "by_key": [
                {
                    "key": r[0],
                    "cost": round(r[1], 6),
                    "prompt_tokens": r[2],
                    "completion_tokens": r[3],
                    "calls": r[4],
                }
                for r in by_key
            ],
            "by_model": [
                {
                    "model": r[0],
                    "cost": round(r[1], 6),
                    "prompt_tokens": r[2],
                    "completion_tokens": r[3],
                    "calls": r[4],
                }
                for r in by_model
            ],
            "by_client": [
                {
                    "client": r[0] or "",
                    "quota_key": r[1] or "",
                    "cost": round(r[2], 6),
                    "prompt_tokens": r[3],
                    "completion_tokens": r[4],
                    "calls": r[5],
                }
                for r in by_client
            ],
            "by_source": [
                {"source": r[0], "calls": r[1], "cost": round(r[2], 6)}
                for r in by_source
            ],
        }

    def reconcile(self, since: float | None = None) -> dict:
        """Join request attempts, costs and budget leases and report gaps."""
        cost_filter = ""
        request_filter = ""
        since_params: tuple = ()
        if since is not None:
            cost_filter = " AND ts >= ?"
            request_filter = " AND ts >= ?"
            since_params = (float(since),)

        def query(sql: str, values: tuple = ()) -> list[tuple]:
            if self._writer is not None:
                return self._writer.query(sql, values)
            with self._lock:
                return self._conn.execute(sql, values).fetchall()

        def scalar(sql: str, values: tuple = ()) -> float:
            rows = query(sql, values)
            return float(rows[0][0] or 0) if rows else 0.0

        has_requests = bool(query("SELECT 1 FROM sqlite_master WHERE type='table' AND name='requests'"))
        has_leases = bool(query("SELECT 1 FROM sqlite_master WHERE type='table' AND name='budget_leases'"))
        linked_cost = scalar(
            "SELECT COALESCE(SUM(cost),0) FROM costs WHERE lease_id != ''" + cost_filter,
            since_params,
        )
        cost_total = scalar("SELECT COALESCE(SUM(cost),0) FROM costs WHERE 1=1" + cost_filter, since_params)

        missing_request = 0
        requests_without_cost = 0
        if has_requests:
            missing_request = int(scalar(
                "SELECT COUNT(*) FROM costs c WHERE c.req_id != '' AND NOT EXISTS "
                "(SELECT 1 FROM requests r WHERE r.req_id=c.req_id)"
                + cost_filter.replace("ts", "c.ts"),
                since_params,
            ))
            requests_without_cost = int(scalar(
                "SELECT COUNT(*) FROM requests r WHERE r.status='ok' AND NOT EXISTS "
                "(SELECT 1 FROM costs c WHERE c.req_id=r.req_id)"
                + request_filter.replace("ts", "r.ts"),
                since_params,
            ))

        settled_leases = 0.0
        leases_without_cost = 0
        duplicate_settlements = 0
        if has_leases:
            lease_time = " AND settled_at >= ?" if since is not None else ""
            settled_leases = scalar(
                "SELECT COALESCE(SUM(actual_cost),0) FROM budget_leases "
                "WHERE state='settled'" + lease_time,
                since_params,
            )
            leases_without_cost = int(scalar(
                "SELECT COUNT(*) FROM budget_leases l WHERE l.state='settled' "
                "AND l.actual_cost>0 AND NOT EXISTS "
                "(SELECT 1 FROM costs c WHERE c.lease_id=l.id)"
                + lease_time.replace("settled_at", "l.settled_at"),
                since_params,
            ))
            if query("SELECT 1 FROM sqlite_master WHERE type='table' AND name='budget_events'"):
                duplicate_settlements = int(scalar(
                    "SELECT COALESCE(SUM(n-1),0) FROM (SELECT lease_id,COUNT(*) n "
                    "FROM budget_events WHERE event_type IN ('settled','released') "
                    "GROUP BY lease_id HAVING COUNT(*)>1)"
                ))

        sources = query(
            "SELECT cost_source,COUNT(*),COALESCE(SUM(cost),0) FROM costs "
            "WHERE 1=1" + cost_filter + " GROUP BY cost_source",
            since_params,
        )
        delta = round(linked_cost - settled_leases, 9)
        return {
            "ok": (
                missing_request == 0
                and requests_without_cost == 0
                and leases_without_cost == 0
                and duplicate_settlements == 0
                and abs(delta) < 1e-6
            ),
            "cost_total": round(cost_total, 9),
            "linked_cost_total": round(linked_cost, 9),
            "settled_lease_total": round(settled_leases, 9),
            "unexplained_delta": delta,
            "missing_request_rows": missing_request,
            "successful_requests_without_cost": requests_without_cost,
            "settled_leases_without_cost": leases_without_cost,
            "duplicate_settlements": duplicate_settlements,
            "by_source": [
                {"source": row[0], "rows": row[1], "cost": round(row[2], 9)} for row in sources
            ],
        }

    def close(self) -> None:
        if self._writer is None:
            with self._lock:
                self._conn.close()
