"""Retention must remove content without destroying accounting history."""

import time

from polygate.budget import BudgetLedger
from polygate.cost import CostTracker
from polygate.db import BatchWriter, sqlite_storage_snapshot
from polygate.requestlog import RequestLog
from polygate.retention import expire_before
from polygate.store import UsageStore


def test_retention_expires_bodies_but_keeps_ledgers(tmp_path):
    db_path = str(tmp_path / "retention.db")
    writer = BatchWriter(db_path)
    usage = UsageStore(db_path, writer=writer)
    requests = RequestLog(db_path, writer=writer)
    costs = CostTracker(db_path, writer=writer)
    budget = BudgetLedger(db_path, writer=writer)
    old = time.time() - 90 * 86400
    try:
        usage.record("m", "p", "ok", 10, 2, ts=old)
        requests.log(
            req_id="req-old",
            logical_id="logical-old",
            endpoint="/v1/chat/completions",
            model="m",
            provider="p",
            key_label="secret-key-label",
            status="ok",
            status_code=200,
            request={"messages": [{"role": "user", "content": "sensitive prompt"}]},
            response={"choices": [{"message": {"content": "sensitive answer"}}]},
            client="client-a",
            delivery_state="response_started",
            ts=old,
        )
        costs.add(
            "secret-key-label",
            "m",
            10,
            2,
            0.25,
            "client-a",
            ts=old,
            req_id="req-old",
            logical_id="logical-old",
            lease_id="lease-old",
        )
        reservation = budget.reserve(
            client="client-a",
            period_start=0.0,
            limit=1.0,
            reserved_cost=0.25,
            baseline_cost=0.0,
            ttl_seconds=60,
            logical_id="logical-old",
        )
        assert reservation.lease is not None
        budget.bind_attempt(
            reservation.lease.id,
            logical_id="logical-old",
            req_id="req-old",
            provider="p",
        )
        budget.settle(reservation.lease.id, 0.25, req_id="req-old")
        assert writer.flush()

        result = expire_before(writer, time.time() - 30 * 86400)
        assert result == {"calls_deleted": 1, "request_bodies_expired": 1, "batches": 1}

        assert writer.query_one("SELECT COUNT(*) FROM calls")[0] == 0
        request_row = writer.query_one(
            "SELECT req_id,logical_id,status,request_json,response_json,truncated,delivery_state "
            "FROM requests"
        )
        assert request_row == ("req-old", "logical-old", "ok", None, None, 1, "response_started")
        assert writer.query_one("SELECT COUNT(*) FROM costs")[0] == 1
        assert writer.query_one("SELECT COUNT(*) FROM budget_leases")[0] == 1
        assert writer.query_one("SELECT COUNT(*) FROM budget_events")[0] == 3
        storage = sqlite_storage_snapshot(db_path)
        assert storage["database_bytes"] > 0
        assert storage["disk_total_bytes"] >= storage["disk_free_bytes"]
    finally:
        writer.close()
        budget.close()
