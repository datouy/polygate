"""OpenAI error-surface and configured-model availability tests."""

from fastapi.testclient import TestClient

from polygate.server import create_app


def test_configured_model_without_route_returns_503(tmp_path):
    app = create_app(
        {
            "db_path": str(tmp_path / "route.db"),
            "health": {"enabled": False},
            "providers": {"mock": {"base_url": "http://127.0.0.1:9/v1", "api_keys": []}},
            "models": [{"name": "public", "providers": [{"provider": "mock", "model": "upstream"}]}],
        }
    )
    with TestClient(app) as client:
        listed = client.get("/v1/models")
        assert listed.status_code == 200
        assert [item["id"] for item in listed.json()["data"]] == ["public"]

        response = client.post(
            "/v1/chat/completions",
            json={"model": "public", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert response.status_code == 503
        assert response.json()["error"]["type"] == "service_unavailable"
        assert response.json()["error"]["code"] == "no_healthy_route"
        assert response.headers["Retry-After"] == "5"


def test_unknown_model_still_returns_404(tmp_path):
    app = create_app(
        {
            "db_path": str(tmp_path / "unknown.db"),
            "health": {"enabled": False},
            "providers": {"mock": {"base_url": "http://127.0.0.1:9/v1", "api_key": "x"}},
            "models": [{"name": "public", "providers": [{"provider": "mock", "model": "upstream"}]}],
        }
    )
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "missing", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert response.status_code == 404
        assert response.json()["error"]["type"] == "not_found_error"


def test_missing_model_has_openai_validation_shape(tmp_path):
    app = create_app(
        {
            "db_path": str(tmp_path / "validation.db"),
            "health": {"enabled": False},
            "providers": {"mock": {"base_url": "http://127.0.0.1:9/v1", "api_key": "x"}},
            "models": [{"name": "public", "providers": [{"provider": "mock", "model": "upstream"}]}],
        }
    )
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}]},
        )
        assert response.status_code == 422
        assert response.json()["error"] == {
            "message": "Field required",
            "type": "invalid_request_error",
            "param": "model",
            "code": "missing_required_parameter",
        }
        assert response.headers["X-Request-ID"]
