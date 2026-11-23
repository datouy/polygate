import sqlite3

import pytest
from fastapi.testclient import TestClient

from polygate.server import create_app


def _app(db_path):
    return create_app({
        "db_path": str(db_path),
        "health": {"enabled": False},
        "auth": {"api_key": "gateway-key", "admin_key": "compat-owner-key"},
        "budget": {
            "default_max_output_tokens": 50,
            "bytes_per_token": 2,
            "reservation_ttl": 900,
        },
        "providers": {
            "mock": {"base_url": "http://127.0.0.1:9/v1", "api_key": "upstream"},
        },
        "models": [{"name": "m", "providers": [{"provider": "mock", "model": "m"}]}],
    })


def _csrf(client):
    return {"X-CSRF-Token": client.cookies.get("polygate_csrf")}


def _login(client, username, password):
    return client.post("/v1/admin/login", json={"username": username, "password": password})


def test_session_login_csrf_roles_and_last_owner(monkeypatch, tmp_path):
    monkeypatch.setenv("POLYGATE_ADMIN_USERNAME", "root")
    monkeypatch.setenv("POLYGATE_ADMIN_PASSWORD", "root-password-123")
    db = tmp_path / "governance.db"
    with TestClient(_app(db)) as client:
        assert client.get("/v1/admin/me").status_code == 401
        assert _login(client, "root", "wrong-password").status_code == 401
        login = _login(client, "root", "root-password-123")
        assert login.status_code == 200, login.text
        assert client.cookies.get("polygate_session")
        assert client.cookies.get("polygate_csrf")

        me = client.get("/v1/admin/me")
        assert me.status_code == 200
        assert me.json()["role"] == "owner"
        assert me.json()["method"] == "session"

        users = client.get("/v1/admin/users", headers=_csrf(client))
        assert users.status_code == 200
        owner = users.json()[0]
        denied = client.patch(
            f"/v1/admin/users/{owner['id']}",
            headers=_csrf(client),
            json={"active": False},
        )
        assert denied.status_code == 409
        assert "last active owner" in denied.text

        created = client.post(
            "/v1/admin/users",
            headers=_csrf(client),
            json={
                "username": "viewer",
                "password": "viewer-password-123",
                "role": "viewer",
                "display_name": "只读同事",
            },
        )
        assert created.status_code == 201, created.text
        assert client.post("/v1/admin/logout").status_code == 403
        assert client.post("/v1/admin/logout", headers=_csrf(client)).status_code == 200

        assert _login(client, "viewer", "viewer-password-123").status_code == 200
        assert client.get("/v1/admin/me").json()["role"] == "viewer"
        assert client.get("/v1/config").status_code == 200
        assert client.get("/v1/client-keys").status_code == 200
        assert client.get("/v1/admin/users", headers=_csrf(client)).status_code == 403
        assert client.post("/v1/client-keys", headers=_csrf(client), json={"name": "x"}).status_code == 403
        assert client.post(
            "/v1/providers/mock/test", headers=_csrf(client), json={}
        ).status_code == 403

        assert client.get("/v1/audit", headers={"Authorization": "Bearer compat-owner-key"}).status_code == 200
        audit = client.get(
            "/v1/audit?limit=100",
            headers={"Authorization": "Bearer compat-owner-key"},
        ).json()["items"]
        assert any(item["action"] == "admin.login" and item["outcome"] == "denied" for item in audit)
        assert any(item["action"] == "admin.user.create" for item in audit)

    connection = sqlite3.connect(db)
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        connection.execute("UPDATE audit_events SET actor='tampered'")
    connection.close()


def test_config_history_and_rollback(tmp_path):
    db = tmp_path / "history.db"
    owner = {"Authorization": "Bearer compat-owner-key"}
    with TestClient(_app(db)) as client:
        first = client.put(
            "/v1/config",
            headers=owner,
            json={"budget": {"default_max_output_tokens": 111}},
        )
        assert first.status_code == 200, first.text
        second = client.put(
            "/v1/config",
            headers=owner,
            json={"budget": {"default_max_output_tokens": 222}},
        )
        assert second.status_code == 200, second.text
        history = client.get("/v1/config/history", headers=owner).json()
        startup = next(item for item in history if item["action"] == "startup")
        assert startup["revision"] == "" or startup["id"] > 0

        rolled_back = client.post(
            "/v1/config/rollback",
            headers=owner,
            json={"version_id": startup["id"]},
        )
        assert rolled_back.status_code == 200, rolled_back.text
        config = client.get("/v1/config", headers=owner).json()
        assert config["budget"]["default_max_output_tokens"] == 50
        audit = client.get("/v1/audit", headers=owner).json()["items"]
        assert audit[0]["action"] == "config.rollback"


def test_client_key_workspace_scope(tmp_path):
    db = tmp_path / "keys.db"
    owner = {"Authorization": "Bearer compat-owner-key"}
    with TestClient(_app(db)) as client:
        first = client.post(
            "/v1/client-keys",
            headers=owner,
            json={"name": "service", "workspace": "team-a", "department": "data"},
        )
        second = client.post(
            "/v1/client-keys",
            headers=owner,
            json={"name": "service", "workspace": "team-b", "department": "ops"},
        )
        duplicate = client.post(
            "/v1/client-keys",
            headers=owner,
            json={"name": "service", "workspace": "team-a"},
        )
        assert first.status_code == second.status_code == 200
        assert duplicate.status_code == 409
        records = client.get("/v1/client-keys", headers=owner).json()
        assert {(item["workspace"], item["department"]) for item in records} == {
            ("team-a", "data"),
            ("team-b", "ops"),
        }


def test_secure_mode_rejects_default_credentials_and_missing_master_key(monkeypatch):
    monkeypatch.setenv("POLYGATE_REQUIRE_SECURE", "1")
    monkeypatch.delenv("POLYGATE_MASTER_KEY", raising=False)
    monkeypatch.delenv("POLYGATE_ADMIN_PASSWORD", raising=False)
    config = {
        "auth": {"api_key": "change-me", "admin_key": ""},
        "providers": {"mock": {"base_url": "http://127.0.0.1:9/v1", "api_key": "upstream"}},
        "models": [{"name": "m", "providers": [{"provider": "mock", "model": "m"}]}],
    }
    with pytest.raises(RuntimeError, match="secure mode configuration rejected"):
        create_app(config)


def test_secure_mode_rejects_short_admin_password(monkeypatch):
    monkeypatch.setenv("POLYGATE_REQUIRE_SECURE", "1")
    monkeypatch.setenv("POLYGATE_MASTER_KEY", "master-key-for-test-with-32-characters")
    monkeypatch.setenv("POLYGATE_ADMIN_PASSWORD", "short")
    config = {
        "auth": {"api_key": "gateway-key", "admin_key": "change-me"},
        "providers": {"mock": {"base_url": "http://127.0.0.1:9/v1", "api_key": "upstream"}},
        "models": [{"name": "m", "providers": [{"provider": "mock", "model": "m"}]}],
    }
    with pytest.raises(RuntimeError, match="at least 10 characters"):
        create_app(config)


def test_secure_mode_rejects_short_master_key(monkeypatch):
    monkeypatch.setenv("POLYGATE_REQUIRE_SECURE", "1")
    monkeypatch.setenv("POLYGATE_MASTER_KEY", "too-short")
    monkeypatch.setenv("POLYGATE_ADMIN_PASSWORD", "production-password-123")
    config = {
        "auth": {"api_key": "gateway-key", "admin_key": "change-me"},
        "providers": {"mock": {"base_url": "http://127.0.0.1:9/v1", "api_key": "upstream"}},
        "models": [{"name": "m", "providers": [{"provider": "mock", "model": "m"}]}],
    }
    with pytest.raises(RuntimeError, match="at least 32 characters"):
        create_app(config)
