#!/usr/bin/env python3
"""Exercise polygate's SQLite write path, backup and restore on synthetic rows.

The script never contacts an LLM provider. It uses the production BatchWriter,
RequestLog and CostTracker classes against a temporary database, records queue
statistics, creates a verified online backup, and restores it to a new path.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from polygate import __version__  # noqa: E402
from polygate.backup import create_backup, restore_backup  # noqa: E402
from polygate.cost import CostTracker, compute_cost  # noqa: E402
from polygate.db import BatchWriter, sqlite_storage_snapshot  # noqa: E402
from polygate.requestlog import RequestLog  # noqa: E402


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(len(ordered) * fraction) - 1))
    return round(ordered[index], 3)


def _row_counts(path: Path) -> dict[str, int]:
    conn = sqlite3.connect(path)
    try:
        return {
            "requests": int(conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0]),
            "costs": int(conn.execute("SELECT COUNT(*) FROM costs").fetchone()[0]),
        }
    finally:
        conn.close()


def _integrity(path: Path) -> str:
    conn = sqlite3.connect(path)
    try:
        return str(conn.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        conn.close()


def _reconcile(path: Path) -> dict:
    tracker = CostTracker(str(path))
    try:
        return tracker.reconcile()
    finally:
        tracker.close()


def run_drill(*, rows: int, workdir: Path) -> dict:
    if rows < 1:
        raise ValueError("rows must be positive")
    workdir.mkdir(parents=True, exist_ok=True)
    db_path = workdir / "capacity.db"
    backup_dir = workdir / "snapshot"
    restored_path = workdir / "restored.db"

    writer = BatchWriter(str(db_path))
    request_log = RequestLog(str(db_path), writer=writer)
    costs = CostTracker(str(db_path), writer=writer)
    pricing = {"benchmark-model": {"input": 2.0, "output": 8.0}}
    latencies: list[float] = []
    started = time.perf_counter()
    try:
        for index in range(rows):
            req_id = f"capacity-{index:09d}"
            logical_id = f"logical-{index:09d}"
            latency_ms = 20.0 + float((index * 37) % 480)
            latencies.append(latency_ms)
            request_log.log(
                req_id=req_id,
                logical_id=logical_id,
                endpoint="/v1/chat/completions",
                model="benchmark-model",
                provider="synthetic",
                key_label="synthetic-key",
                status="ok",
                status_code=200,
                latency_ms=latency_ms,
                request={"model": "benchmark-model", "messages": []},
                response={"id": req_id, "object": "chat.completion", "choices": []},
                upstream_model="benchmark-upstream",
                client="capacity-drill",
                delivery_state="response_started",
            )
            costs.add(
                "synthetic-key",
                "benchmark-model",
                100,
                20,
                compute_cost(100, 20, pricing, "benchmark-model"),
                client="capacity-drill",
                req_id=req_id,
                logical_id=logical_id,
                cost_source="actual",
                pricing_revision="capacity-drill",
            )
        enqueue_seconds = time.perf_counter() - started
        flush_ok = writer.flush(timeout=max(30.0, rows / 500.0))
        total_write_seconds = time.perf_counter() - started
        writer_stats = writer.snapshot()
        storage_during_writes = sqlite_storage_snapshot(str(db_path))
    finally:
        request_log.close()
        costs.close()
        writer.close()

    source_counts = _row_counts(db_path)
    source_integrity = _integrity(db_path)
    backup_started = time.perf_counter()
    manifest = create_backup(db_path, backup_dir)
    backup_seconds = time.perf_counter() - backup_started

    restore_started = time.perf_counter()
    restore_result = restore_backup(backup_dir, restored_path, force=True)
    restore_seconds = time.perf_counter() - restore_started
    restored_counts = _row_counts(restored_path)
    restored_integrity = _integrity(restored_path)
    reconciliation = _reconcile(restored_path)

    expected_writes = rows * 2
    accounted_writes = int(writer_stats["written"]) + int(writer_stats["failed"]) + int(writer_stats["dropped"])
    report = {
        "format": "polygate-sqlite-capacity-drill-v1",
        "run_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "polygate_version": __version__,
        "provider_calls": 0,
        "latency_source": "synthetic_rows_not_service_load",
        "rows_requested": rows,
        "eventual_writes_expected": expected_writes,
        "eventual_writes_accounted": accounted_writes,
        "enqueue_seconds": round(enqueue_seconds, 6),
        "write_seconds": round(total_write_seconds, 6),
        "requested_enqueue_rate": round(rows / enqueue_seconds, 3) if enqueue_seconds else 0.0,
        "stored_rows_per_second": (
            round(source_counts["requests"] / total_write_seconds, 3) if total_write_seconds else 0.0
        ),
        "eventual_flush_ok": flush_ok,
        "writer": writer_stats,
        "storage_during_writes": storage_during_writes,
        "stored_rows": source_counts,
        "source_integrity": source_integrity,
        "synthetic_latency_ms": {
            "p50": _percentile(latencies, 0.50),
            "p95": _percentile(latencies, 0.95),
            "p99": _percentile(latencies, 0.99),
        },
        "backup_seconds": round(backup_seconds, 6),
        "backup_database_bytes": int(manifest["database"]["size"]),
        "backup_sha256": manifest["database"]["sha256"],
        "backup_schema_versions": manifest["schema_versions"],
        "restore_seconds": round(restore_seconds, 6),
        "restore_integrity": restored_integrity,
        "restore_schema_versions": restore_result["schema_versions"],
        "restored_rows": restored_counts,
        "reconciliation": reconciliation,
    }
    report["gate"] = {
        "passed": bool(
            flush_ok
            and accounted_writes == expected_writes
            and int(writer_stats["dropped"]) == 0
            and int(writer_stats["failed"]) == 0
            and int(writer_stats["flush_timeouts"]) == 0
            and source_counts == {"requests": rows, "costs": rows}
            and restored_counts == source_counts
            and source_integrity == "ok"
            and restored_integrity == "ok"
            and reconciliation.get("ok") is True
        ),
        "criteria": [
            "flush completed",
            "written+failed+dropped equals two writes per request",
            "no dropped writes, failed writes or flush timeouts",
            "request and cost row counts equal the input",
            "backup and restore integrity_check both return ok",
            "billing reconciliation reports ok",
        ],
    }
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=10_000, help="synthetic logical requests to write")
    parser.add_argument("--workdir", type=Path, help="keep evidence in this directory")
    parser.add_argument("--output", type=Path, help="write the JSON report to this file")
    parser.add_argument("--strict", action="store_true", help="return non-zero when the gate fails")
    args = parser.parse_args()

    temporary: tempfile.TemporaryDirectory[str] | None = None
    if args.workdir is None:
        temporary = tempfile.TemporaryDirectory(prefix="polygate-capacity-")
        workdir = Path(temporary.name)
    else:
        workdir = args.workdir.resolve()
    try:
        report = run_drill(rows=args.rows, workdir=workdir)
        encoded = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(encoded, encoding="utf-8")
        print(encoded, end="")
        return 0 if report["gate"]["passed"] or not args.strict else 1
    finally:
        if temporary is not None:
            temporary.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
