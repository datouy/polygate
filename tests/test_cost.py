"""成本记账单元测试。"""

import sqlite3

import pytest

from polygate.budget import BudgetLedger, estimate_cost_upper_bound
from polygate.cost import CostTracker, compute_cost


def test_compute_cost():
    pricing = {"m": {"input": 2, "output": 8}}
    assert compute_cost(1_000_000, 0, pricing, "m") == 2.0
    assert compute_cost(0, 1_000_000, pricing, "m") == 8.0
    assert compute_cost(500_000, 250_000, pricing, "m") == 3.0  # 1.0 + 2.0


def test_compute_cost_default():
    pricing = {"*": {"input": 10, "output": 10}}
    assert compute_cost(100_000, 100_000, pricing, "unknown") == 2.0


def test_compute_cost_no_pricing():
    assert compute_cost(100, 100, {}, "m") == 0.0


def test_compute_cost_route_override_cached_tokens_and_non_token_units():
    pricing = {"m": {"input": 2, "output": 8, "cached_input": 1}}
    cost = compute_cost(
        1_000_000,
        100_000,
        pricing,
        "m",
        route_pricing={
            "per_request": 0.01,
            "per_image": 0.25,
            "per_document": 0.001,
        },
        units={"requests": 1, "images": 2, "documents": 10},
        cached_prompt_tokens=400_000,
    )
    assert abs(cost - (1.2 + 0.4 + 0.8 + 0.01 + 0.5 + 0.01)) < 1e-9


def test_cost_tracker(tmp_path):
    c = CostTracker(str(tmp_path / "c.db"))
    c.add("key1", "m", 1_000_000, 0, 2.0)
    c.add("key1", "m2", 0, 1_000_000, 8.0)
    c.add("key2", "m", 100, 100, 0.1)
    s = c.summary()
    assert abs(s["total"] - 10.1) < 1e-9
    keys = {r["key"]: r["cost"] for r in s["by_key"]}
    assert abs(keys["key1"] - 10.0) < 1e-9
    assert abs(keys["key2"] - 0.1) < 1e-9
    models = {r["model"]: r["cost"] for r in s["by_model"]}
    assert abs(models["m"] - 2.1) < 1e-9
    assert abs(models["m2"] - 8.0) < 1e-9
    c.close()


@pytest.mark.parametrize(
    ("payload", "pricing", "expected"),
    [
        ({"model": "m"}, {"m": {"per_request": 1.25}}, 1.25),
        ({"model": "m", "n": 2}, {"m": {"per_image": 0.7}}, 1.4),
        (
            {"model": "m", "messages": [{"role": "user", "content": "abcd"}]},
            {"m": {"per_character": 0.01}},
            0.04,
        ),
    ],
)
def test_budget_estimate_counts_non_token_prices(payload, pricing, expected):
    assert estimate_cost_upper_bound(payload, pricing, "m") == pytest.approx(expected)


def test_budget_ledger_uses_full_synchronous_durability(tmp_path):
    ledger = BudgetLedger(str(tmp_path / "budget.db"))
    try:
        assert int(ledger._conn.execute("PRAGMA synchronous").fetchone()[0]) == 2
    finally:
        ledger.close()


def test_cost_migration_handles_table_without_client_or_quota_key(tmp_path):
    db_path = tmp_path / "legacy-cost.db"
    connection = sqlite3.connect(db_path)
    connection.executescript(
        """
        CREATE TABLE costs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            key_label TEXT NOT NULL,
            model TEXT NOT NULL,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            cost REAL NOT NULL DEFAULT 0
        );
        INSERT INTO costs(ts,key_label,model,prompt_tokens,completion_tokens,cost)
        VALUES(1, 'legacy-key', 'legacy-model', 10, 2, 0.25);
        """
    )
    connection.commit()
    connection.close()

    tracker = CostTracker(str(db_path))
    try:
        connection = sqlite3.connect(db_path)
        try:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(costs)")}
            assert {"client", "quota_key"} <= columns
            assert connection.execute(
                "SELECT client,quota_key FROM costs WHERE id=1"
            ).fetchone() == ("", "")
        finally:
            connection.close()
    finally:
        tracker.close()
