"""End-to-end budget, usage fallback and reconciliation invariants."""

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fastapi.testclient import TestClient

from polygate.budget import BudgetLedger
from polygate.server import create_app

_CLIENT_KEY = "client-test-secret"
_ADMIN_HEADERS = {"Authorization": "Bearer admin-test-secret"}
_CLIENT_HEADERS = {"Authorization": f"Bearer {_CLIENT_KEY}"}


class BudgetUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    include_usage = True
    prompt_tokens = 1_000_000
    completion_tokens = 1_000_000
    calls = 0

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        type(self).calls += 1
        payload = {
            "id": "budget-test",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
        }
        if type(self).include_usage:
            payload["usage"] = {
                "prompt_tokens": type(self).prompt_tokens,
                "completion_tokens": type(self).completion_tokens,
                "total_tokens": type(self).prompt_tokens + type(self).completion_tokens,
            }
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True


def _upstream(handler=BudgetUpstream):
    handler.calls = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _app(port: int, db_path: str, *, models, pricing, budget=1.0):
    return create_app(
        {
            "db_path": db_path,
            "health": {"enabled": False},
            "providers": {
                "mock": {
                    "base_url": f"http://127.0.0.1:{port}/v1",
                    "api_key": "upstream-key",
                }
            },
            "models": models,
            "pricing": pricing,
            "budget": {"mode": "strict"},
            "auth": {
                "api_key": "gateway-test-secret",
                "admin_key": "admin-test-secret",
                "client_keys": [
                    {
                        "key": _CLIENT_KEY,
                        "name": "billing-client",
                        "monthly_budget": budget,
                    }
                ],
            },
        }
    )


def test_budget_overrun_is_linked_and_reconciled(tmp_path):
    server = _upstream()
    db_path = str(tmp_path / "billing.db")
    app = _app(
        server.server_address[1],
        db_path,
        models=[{"name": "m", "providers": [{"provider": "mock", "model": "m"}]}],
        pricing={"m": {"input": 2, "output": 8}},
        budget=0.001,
    )
    try:
        with TestClient(app) as client:
            first = client.post(
                "/v1/chat/completions",
                headers=_CLIENT_HEADERS,
                json={
                    "model": "m",
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 1,
                },
            )
            assert first.status_code == 200, first.text
            second = client.post(
                "/v1/chat/completions",
                headers=_CLIENT_HEADERS,
                json={"model": "m", "messages": [{"role": "user", "content": "again"}]},
            )
            assert second.status_code == 403
            assert second.json()["error"]["type"] == "insufficient_quota"

            reconciled = client.get("/v1/billing/reconcile", headers=_ADMIN_HEADERS)
            assert reconciled.status_code == 200, reconciled.text
            report = reconciled.json()
            assert report["ok"] is True
            assert report["unexplained_delta"] == 0
            assert report["missing_request_rows"] == 0
            assert report["successful_requests_without_cost"] == 0
            assert report["settled_leases_without_cost"] == 0
            assert report["duplicate_settlements"] == 0
            assert {item["source"] for item in report["by_source"]} == {"actual"}

            with sqlite3.connect(db_path) as conn:
                request_row = conn.execute(
                    "SELECT req_id,logical_id,delivery_state FROM requests"
                ).fetchone()
                cost_row = conn.execute(
                    "SELECT cost,req_id,logical_id,lease_id,cost_source,pricing_revision "
                    "FROM costs"
                ).fetchone()
                lease_row = conn.execute(
                    "SELECT logical_id,state,actual_cost FROM budget_leases"
                ).fetchone()
                attempts = conn.execute(
                    "SELECT req_id,logical_id FROM budget_lease_attempts"
                ).fetchall()
                events = conn.execute(
                    "SELECT event_type,COUNT(*) FROM budget_events GROUP BY event_type"
                ).fetchall()

            req_id, logical_id, delivery_state = request_row
            cost, cost_req_id, cost_logical_id, lease_id, source, revision = cost_row
            assert delivery_state == "response_started"
            assert cost == 10.0
            assert cost_req_id == req_id
            assert cost_logical_id == logical_id
            assert lease_id
            assert source == "actual"
            assert revision
            assert lease_row == (logical_id, "settled", 10.0)
            assert attempts == [(req_id, logical_id)]
            assert dict(events) == {"attempt": 1, "reserved": 1, "settled": 1}
    finally:
        server.shutdown()


def test_missing_usage_uses_estimated_cost_row(tmp_path):
    class NoUsageUpstream(BudgetUpstream):
        include_usage = False

    server = _upstream(NoUsageUpstream)
    db_path = str(tmp_path / "no-usage.db")
    app = _app(
        server.server_address[1],
        db_path,
        models=[{"name": "m", "providers": [{"provider": "mock", "model": "m"}]}],
        pricing={"m": {"input": 2, "output": 8}},
        budget=1.0,
    )
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                headers=_CLIENT_HEADERS,
                json={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert response.status_code == 200, response.text
            report = client.get(
                "/v1/billing/reconcile", headers=_ADMIN_HEADERS
            ).json()
            assert report["ok"] is True
            assert report["by_source"] == [
                {"source": "estimated", "rows": 1, "cost": report["linked_cost_total"]}
            ]
            assert report["linked_cost_total"] > 0

            with sqlite3.connect(db_path) as conn:
                cost = conn.execute(
                    "SELECT cost,cost_source,lease_id FROM costs"
                ).fetchone()
                lease = conn.execute(
                    "SELECT actual_cost FROM budget_leases"
                ).fetchone()[0]
            assert cost[1] == "estimated"
            assert cost[0] == lease
    finally:
        server.shutdown()


def test_budgeted_unpriced_model_fails_closed(tmp_path):
    server = _upstream()
    app = _app(
        server.server_address[1],
        str(tmp_path / "unpriced.db"),
        models=[{"name": "m", "providers": [{"provider": "mock", "model": "m"}]}],
        pricing={},
        budget=1.0,
    )
    try:
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                headers=_CLIENT_HEADERS,
                json={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert response.status_code == 403
            assert "pricing unavailable" in response.text
            assert BudgetUpstream.calls == 0
    finally:
        server.shutdown()


def test_repeated_settlement_is_idempotent(tmp_path):
    ledger = BudgetLedger(str(tmp_path / "idempotent.db"))
    try:
        reservation = ledger.reserve(
            client="client-a",
            period_start=0.0,
            limit=1.0,
            reserved_cost=0.4,
            baseline_cost=0.0,
            ttl_seconds=60,
            logical_id="logical-a",
        )
        assert reservation.lease is not None
        lease_id = reservation.lease.id
        ledger.bind_attempt(
            lease_id,
            logical_id="logical-a",
            req_id="request-a",
            provider="mock",
        )
        ledger.settle(lease_id, 0.2, source="actual", req_id="request-a")
        ledger.settle(lease_id, 99.0, source="actual", req_id="request-a")

        with sqlite3.connect(tmp_path / "idempotent.db") as conn:
            lease = conn.execute(
                "SELECT state,actual_cost,reserved_cost,settlement_source FROM budget_leases WHERE id=?",
                (lease_id,),
            ).fetchone()
            settlements = conn.execute(
                "SELECT COUNT(*),SUM(amount) FROM budget_events WHERE lease_id=? AND event_type='settled'",
                (lease_id,),
            ).fetchone()
        assert lease == ("settled", 0.2, 0.0, "actual")
        assert settlements == (1, 0.2)
    finally:
        ledger.close()
