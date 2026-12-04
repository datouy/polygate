"""跨进程预算预占账本。

预算请求在调用上游前以保守成本上限预占额度，调用结束后按实际 usage 结算。
SQLite 的 ``BEGIN IMMEDIATE`` 保证同一数据库上的检查与插入具备原子性；
多进程共享数据库时不会因为“先查后写”同时穿过预算。
估算不是绝对费用上限：实际 usage、非 token 计价或定价误差仍可产生超额。
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass

from .db import BatchWriter
from .schema import SCHEMA_VERSIONS, ensure_schema_version

_SCHEMA = """
CREATE TABLE IF NOT EXISTS budget_periods (
    client TEXT NOT NULL,
    period_start REAL NOT NULL,
    baseline_cost REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(client, period_start)
);
CREATE TABLE IF NOT EXISTS budget_leases (
    id TEXT PRIMARY KEY,
    client TEXT NOT NULL,
    period_start REAL NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    reserved_cost REAL NOT NULL DEFAULT 0,
    actual_cost REAL,
    state TEXT NOT NULL,
    logical_id TEXT NOT NULL DEFAULT '',
    settled_at REAL,
    settlement_source TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_budget_lease_client_period
    ON budget_leases(client, period_start, state, expires_at);
CREATE TABLE IF NOT EXISTS budget_lease_attempts (
    lease_id TEXT NOT NULL,
    req_id TEXT NOT NULL,
    logical_id TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL,
    PRIMARY KEY(lease_id, req_id)
);
CREATE INDEX IF NOT EXISTS idx_budget_attempt_req ON budget_lease_attempts(req_id);
CREATE TABLE IF NOT EXISTS budget_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    ts REAL NOT NULL,
    lease_id TEXT NOT NULL,
    logical_id TEXT NOT NULL DEFAULT '',
    req_id TEXT NOT NULL DEFAULT '',
    client TEXT NOT NULL,
    event_type TEXT NOT NULL,
    amount REAL NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_budget_events_lease ON budget_events(lease_id, id);
"""


@dataclass(frozen=True)
class BudgetLease:
    id: str
    client: str
    period_start: float
    reserved_cost: float
    expires_at: float
    logical_id: str = ""


@dataclass(frozen=True)
class BudgetReservation:
    lease: BudgetLease | None
    reason: str | None
    used: float
    limit: float
    reserved: float


def pricing_for_model(pricing: dict, model: str) -> dict:
    value = pricing.get(model) or pricing.get("*") or {}
    return value if isinstance(value, dict) else {}


def has_positive_pricing(pricing: dict, model: str) -> bool:
    price = pricing_for_model(pricing, model)
    for field in (
        "input",
        "output",
        "cached_input",
        "per_request",
        "per_image",
        "per_second",
        "per_character",
        "per_document",
    ):
        try:
            if float(price.get(field, 0) or 0) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def estimate_tokens_upper_bound(
    payload: dict,
    *,
    default_max_output_tokens: int = 4096,
    bytes_per_token: float = 2.0,
    completion_is_relevant: bool = True,
) -> int:
    """Estimate tokens for a per-client TPM reservation.

    This deliberately debits a conservative upper bound before the upstream
    call.  It protects a tenant even when a provider omits usage or a stream
    never reaches its terminal event.
    """
    try:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        raw = str(payload)
    divisor = max(0.25, float(bytes_per_token or 2.0))
    prompt_tokens = max(1, math.ceil(len(raw.encode("utf-8")) / divisor))
    completion_tokens = 0
    if completion_is_relevant:
        raw_limit = payload.get("max_completion_tokens", payload.get("max_tokens"))
        try:
            completion_tokens = int(raw_limit or default_max_output_tokens)
        except (TypeError, ValueError):
            completion_tokens = int(default_max_output_tokens)
        completion_tokens = max(0, completion_tokens)
    return prompt_tokens + completion_tokens


def _text_character_count(value) -> int:
    """Count user-visible text for per-character pricing."""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        return sum(_text_character_count(item) for item in value)
    if isinstance(value, dict):
        return sum(
            _text_character_count(item)
            for key, item in value.items()
            if key in {"content", "text", "input", "instructions", "prompt"}
        )
    return 0


def estimate_cost_upper_bound(
    payload: dict,
    pricing: dict,
    model: str,
    *,
    default_max_output_tokens: int = 4096,
    bytes_per_token: float = 2.0,
    completion_is_relevant: bool = True,
    route_pricing: dict | None = None,
) -> float:
    """按请求 JSON 体积与输出上限估算成本，用于预算预占。"""
    price = pricing_for_model(pricing, model)
    if isinstance(route_pricing, dict):
        price = {**price, **route_pricing}
    input_price = float(price.get("input", 0) or 0) / 1_000_000
    output_price = float(price.get("output", 0) or 0) / 1_000_000
    estimated_tokens = estimate_tokens_upper_bound(
        payload,
        default_max_output_tokens=default_max_output_tokens,
        bytes_per_token=bytes_per_token,
        completion_is_relevant=completion_is_relevant,
    )
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    divisor = max(0.25, float(bytes_per_token or 2.0))
    prompt_tokens = max(1, math.ceil(len(raw.encode("utf-8")) / divisor))
    completion_tokens = max(0, estimated_tokens - prompt_tokens)
    total = prompt_tokens * input_price + completion_tokens * output_price
    total += 1.0 * float(price.get("per_request", 0) or 0)
    try:
        image_count = int(payload.get("n") or 1)
    except (TypeError, ValueError):
        image_count = 1
    total += max(0, image_count) * float(price.get("per_image", 0) or 0)
    input_characters = max(
        _text_character_count(payload.get(field))
        for field in ("input", "prompt", "instructions", "messages")
    )
    total += input_characters * float(price.get("per_character", 0) or 0)
    documents = payload.get("documents")
    document_count = len(documents) if isinstance(documents, list) else 0
    total += document_count * float(price.get("per_document", 0) or 0)
    try:
        duration = float(payload.get("duration_seconds", 0) or 0)
    except (TypeError, ValueError):
        duration = 0.0
    total += max(0.0, duration) * float(price.get("per_second", 0) or 0)
    return total


class BudgetLedger:
    """SQLite 预算预占与结算存储。"""

    def __init__(self, db_path: str, writer: BatchWriter | None = None):
        self._writer = writer
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        # Budget leases gate spending.  Commit acknowledgements must survive a
        # process or host failure, matching the primary accounting database.
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.executescript(_SCHEMA)
        self._migrate()
        ensure_schema_version(
            self._conn,
            "budget",
            SCHEMA_VERSIONS["budget"],
            "budget leases linked to logical requests, attempts and posting events",
        )

    def _migrate(self) -> None:
        """Add accounting links to databases created by previous releases."""
        with self._lock:
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(budget_leases)")}
            if "logical_id" not in columns:
                self._conn.execute(
                    "ALTER TABLE budget_leases ADD COLUMN logical_id TEXT NOT NULL DEFAULT ''"
                )
            if "settled_at" not in columns:
                self._conn.execute("ALTER TABLE budget_leases ADD COLUMN settled_at REAL")
            if "settlement_source" not in columns:
                self._conn.execute(
                    "ALTER TABLE budget_leases ADD COLUMN settlement_source TEXT NOT NULL DEFAULT ''"
                )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_budget_lease_logical "
                "ON budget_leases(logical_id)"
            )
            self._conn.commit()

    def _flush_pending(self) -> None:
        if self._writer is not None:
            self._writer.flush(timeout=5.0)

    def _post_event(
        self,
        *,
        lease_id: str,
        logical_id: str,
        req_id: str,
        client: str,
        event_type: str,
        amount: float,
        source: str,
        metadata: dict | None = None,
        ts: float | None = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO budget_events("
            "event_id,ts,lease_id,logical_id,req_id,client,event_type,amount,source,metadata_json"
            ") VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                uuid.uuid4().hex,
                float(ts if ts is not None else time.time()),
                lease_id,
                logical_id or "",
                req_id or "",
                client,
                event_type,
                max(0.0, float(amount)),
                source or "",
                json.dumps(metadata or {}, ensure_ascii=False, separators=(",", ":")),
            ),
        )

    def reserve(
        self,
        *,
        client: str,
        period_start: float,
        limit: float,
        reserved_cost: float,
        baseline_cost: float,
        ttl_seconds: float,
        logical_id: str = "",
    ) -> BudgetReservation:
        now = time.time()
        expires_at = now + max(1.0, float(ttl_seconds))
        lease_id = uuid.uuid4().hex
        self._flush_pending()
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.execute(
                    "INSERT OR IGNORE INTO budget_periods(client,period_start,baseline_cost) VALUES(?,?,?)",
                    (client, float(period_start), float(baseline_cost)),
                )
                row = self._conn.execute(
                    "SELECT baseline_cost FROM budget_periods WHERE client=? AND period_start=?",
                    (client, float(period_start)),
                ).fetchone()
                baseline = float(row[0]) if row else 0.0
                settled = self._conn.execute(
                    "SELECT COALESCE(SUM(actual_cost),0) FROM budget_leases "
                    "WHERE client=? AND period_start=? AND state='settled'",
                    (client, float(period_start)),
                ).fetchone()[0]
                active = self._conn.execute(
                    "SELECT COALESCE(SUM(reserved_cost),0) FROM budget_leases "
                    "WHERE client=? AND period_start=? AND state='reserved' AND expires_at>?",
                    (client, float(period_start), now),
                ).fetchone()[0]
                # 成本表可能已经落库，而对应租约结算写入因进程中断/队列异常丢失。
                # 取两者较大值，再做活动预占相加，避免异常恢复时低估预算用量。
                completed = max(baseline + float(settled or 0), float(baseline_cost))
                used = completed + float(active or 0)
                if used + float(reserved_cost) > float(limit) + 1e-9:
                    self._conn.execute("ROLLBACK")
                    return BudgetReservation(
                        lease=None,
                        reason=(
                            f"client monthly budget exceeded "
                            f"({used:.4f} used + {float(reserved_cost):.4f} reserve / {float(limit):g})"
                        ),
                        used=used,
                        limit=float(limit),
                        reserved=float(active or 0) + float(reserved_cost),
                    )
                self._conn.execute(
                    "INSERT INTO budget_leases"
                    "(id,client,period_start,created_at,expires_at,reserved_cost,actual_cost,state,logical_id) "
                    "VALUES(?,?,?,?,?,?,NULL,'reserved',?)",
                    (
                        lease_id,
                        client,
                        float(period_start),
                        now,
                        expires_at,
                        float(reserved_cost),
                        logical_id or "",
                    ),
                )
                self._post_event(
                    lease_id=lease_id,
                    logical_id=logical_id,
                    req_id="",
                    client=client,
                    event_type="reserved",
                    amount=float(reserved_cost),
                    source="estimate",
                    metadata={"limit": float(limit), "baseline": float(baseline)},
                    ts=now,
                )
                self._conn.execute("COMMIT")
                return BudgetReservation(
                    lease=BudgetLease(
                        lease_id,
                        client,
                        float(period_start),
                        float(reserved_cost),
                        expires_at,
                        logical_id or "",
                    ),
                    reason=None,
                    used=used,
                    limit=float(limit),
                    reserved=float(active or 0) + float(reserved_cost),
                )
            except Exception:
                try:
                    self._conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise

    def bind_attempt(
        self,
        lease_id: str,
        *,
        logical_id: str,
        req_id: str,
        provider: str,
    ) -> None:
        """Link one upstream attempt to its logical request and budget lease."""
        if not lease_id or not req_id:
            return
        self._flush_pending()
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute(
                    "SELECT client,logical_id,state FROM budget_leases WHERE id=?",
                    (lease_id,),
                ).fetchone()
                if row is None:
                    self._conn.execute("ROLLBACK")
                    return
                client, current_logical, state = str(row[0]), str(row[1] or ""), str(row[2])
                if not current_logical and logical_id:
                    self._conn.execute(
                        "UPDATE budget_leases SET logical_id=? WHERE id=?",
                        (logical_id, lease_id),
                    )
                cursor = self._conn.execute(
                    "INSERT OR IGNORE INTO budget_lease_attempts"
                    "(lease_id,req_id,logical_id,provider,ts) VALUES(?,?,?,?,?)",
                    (lease_id, req_id, logical_id or "", provider or "", time.time()),
                )
                if cursor.rowcount:
                    self._post_event(
                        lease_id=lease_id,
                        logical_id=logical_id,
                        req_id=req_id,
                        client=client,
                        event_type="attempt",
                        amount=0.0,
                        source=state,
                        metadata={"provider": provider or ""},
                    )
                self._conn.execute("COMMIT")
            except Exception:
                try:
                    self._conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise

    def settle(
        self,
        lease_id: str,
        actual_cost: float,
        *,
        released: bool = False,
        source: str = "actual",
        req_id: str = "",
    ) -> None:
        """Settle once and append a posting event in the same transaction."""
        amount = max(0.0, float(actual_cost))
        state = "released" if released and amount <= 0 else "settled"
        self._flush_pending()
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute(
                    "SELECT client,logical_id,state FROM budget_leases WHERE id=?",
                    (lease_id,),
                ).fetchone()
                if row is None or not str(row[2]) == "reserved":
                    self._conn.execute("COMMIT")
                    return
                client, logical_id = str(row[0]), str(row[1] or "")
                now = time.time()
                self._conn.execute(
                    "UPDATE budget_leases SET state=?,actual_cost=?,reserved_cost=0,"
                    "settled_at=?,settlement_source=? WHERE id=? AND state='reserved'",
                    (state, amount, now, source or "", lease_id),
                )
                self._post_event(
                    lease_id=lease_id,
                    logical_id=logical_id,
                    req_id=req_id,
                    client=client,
                    event_type=state,
                    amount=amount,
                    source=source or state,
                    metadata={"released": bool(released)},
                    ts=now,
                )
                self._conn.execute("COMMIT")
            except Exception:
                try:
                    self._conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise

    def usage(self, client: str, period_start: float, baseline_cost: float = 0.0) -> dict:
        now = time.time()
        self._flush_pending()
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.execute(
                    "INSERT OR IGNORE INTO budget_periods(client,period_start,baseline_cost) VALUES(?,?,?)",
                    (client, float(period_start), float(baseline_cost)),
                )
                baseline = self._conn.execute(
                    "SELECT baseline_cost FROM budget_periods WHERE client=? AND period_start=?",
                    (client, float(period_start)),
                ).fetchone()[0]
                settled = self._conn.execute(
                    "SELECT COALESCE(SUM(actual_cost),0) FROM budget_leases "
                    "WHERE client=? AND period_start=? AND state='settled'",
                    (client, float(period_start)),
                ).fetchone()[0]
                active = self._conn.execute(
                    "SELECT COALESCE(SUM(reserved_cost),0) FROM budget_leases "
                    "WHERE client=? AND period_start=? AND state='reserved' AND expires_at>?",
                    (client, float(period_start), now),
                ).fetchone()[0]
                self._conn.execute("COMMIT")
            except Exception:
                try:
                    self._conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        return {
            "baseline": float(baseline or 0),
            "settled": float(settled or 0),
            "reserved": float(active or 0),
            "used": max(float(baseline or 0) + float(settled or 0), float(baseline_cost))
            + float(active or 0),
        }

    def close(self) -> None:
        with self._lock:
            self._conn.close()
