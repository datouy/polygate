from fastapi.testclient import TestClient

from polygate.server import create_app

HEADERS = {"Authorization": "Bearer change-me"}


def test_demo_mode_is_zero_config_and_showcases_gateway():
    app = create_app(demo=True)
    with TestClient(app) as client:
        info = client.get("/v1/demo/status", headers=HEADERS)
        assert info.status_code == 200
        assert info.json()["enabled"] is True
        assert len(info.json()["steps"]) == 5

        chat = client.post(
            "/v1/chat/completions",
            headers=HEADERS,
            json={"model": "demo-chat", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert chat.status_code == 200
        assert "polygate" in chat.json()["choices"][0]["message"]["content"]

        failover = client.post(
            "/v1/chat/completions",
            headers=HEADERS,
            json={"model": "demo-failover", "messages": [{"role": "user", "content": "failover"}]},
        )
        assert failover.status_code == 200
        assert failover.headers["X-Polygate-Provider"] == "demo-backup"
        request_id = failover.headers["X-Request-ID"]
        group = client.get(f"/v1/requests/{request_id}", headers=HEADERS).json()
        assert group["status"] == "ok"
        detail = client.get(f"/v1/requests/groups/{group['logical_id']}", headers=HEADERS).json()
        assert detail["attempt_count"] >= 2

        tools = client.post(
            "/v1/chat/completions",
            headers=HEADERS,
            json={
                "model": "demo-tools",
                "messages": [{"role": "user", "content": "tool request"}],
                "tools": [{"type": "function", "function": {"name": "lookup"}}],
            },
        )
        assert tools.status_code == 200
        assert tools.headers["X-Polygate-Provider"] == "demo-tools"

        replay = client.post(
            "/v1/replay-lab",
            headers=HEADERS,
            json={"request_id": chat.headers["X-Request-ID"], "models": ["demo-replay-a", "demo-replay-b"]},
        )
        assert replay.status_code == 200
        assert [item["model"] for item in replay.json()["results"]] == ["demo-replay-a", "demo-replay-b"]


def test_demo_reset_restores_synthetic_history():
    app = create_app(demo=True)
    with TestClient(app) as client:
        reset = client.post("/v1/demo/reset", headers=HEADERS)
        assert reset.status_code == 200
        assert reset.json()["seeded_calls"] > 0
        history = client.get("/v1/usage/history?days=7", headers=HEADERS).json()
        assert sum(row["calls"] for row in history) > 0
