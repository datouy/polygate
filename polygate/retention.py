"""Bounded, transactionally verified SQLite retention maintenance."""

from __future__ import annotations

import sqlite3

from .db import BatchWriter

DEFAULT_BATCH_ROWS = 5_000
DEFAULT_MAX_BATCHES = 20


def expire_before(
    writer: BatchWriter,
    cutoff: float,
    *,
    batch_rows: int = DEFAULT_BATCH_ROWS,
    max_batches: int = DEFAULT_MAX_BATCHES,
) -> dict[str, int]:
    """Delete old usage rows and redact old request bodies in bounded batches.

    Request metadata, cost rows, budget leases and budget events are retained so
    quota and accounting history remain auditable after content retention ends.
    """
    limit = max(1, int(batch_rows))
    batches = max(1, int(max_batches))
    calls_deleted = 0
    bodies_expired = 0
    completed = 0
    for _ in range(batches):
        with writer.lock:
            try:
                writer.conn.execute("BEGIN IMMEDIATE")
                calls = writer.conn.execute(
                    "DELETE FROM calls WHERE rowid IN ("
                    "SELECT rowid FROM calls WHERE ts < ? LIMIT ?"
                    ")",
                    (float(cutoff), limit),
                )
                bodies = writer.conn.execute(
                    "UPDATE requests SET request_json=NULL,response_json=NULL,truncated=1 "
                    "WHERE rowid IN ("
                    "SELECT rowid FROM requests WHERE ts < ? "
                    "AND (request_json IS NOT NULL OR response_json IS NOT NULL) LIMIT ?"
                    ")",
                    (float(cutoff), limit),
                )
                writer.conn.execute("COMMIT")
            except Exception:
                try:
                    writer.conn.execute("ROLLBACK")
                except sqlite3.DatabaseError:
                    pass
                raise
        changed_calls = max(0, int(calls.rowcount))
        changed_bodies = max(0, int(bodies.rowcount))
        calls_deleted += changed_calls
        bodies_expired += changed_bodies
        completed += 1
        if changed_calls < limit and changed_bodies < limit:
            break
    return {
        "calls_deleted": calls_deleted,
        "request_bodies_expired": bodies_expired,
        "batches": completed,
    }
