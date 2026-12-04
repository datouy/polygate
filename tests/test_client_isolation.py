"""Virtual-key traffic isolation through the real HTTP gateway path."""

import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fastapi.testclient import TestClient

from polygate.server import _cached_tokens_from_payload, _usage_from_payload, create_app

ADMIN = {"Authorization": "Bearer admin-secret"}


class _Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    entered = threading.Event()
    release = threading.Event()
    response_bytes = 0
    response_mode = "ok"
    omit_content_length = False
    block = False
    calls = 0
    calls_lock = threading.Lock()

    def log_message(self, *args):
        pass

    def _json(self, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if self.omit_content_length:
            self.send_header("Connection", "close")
        else:
            self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
        self.wfile.flush()

    def do_POST(self):
        with self.calls_lock:
            type(self).calls += 1
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b"{}"
        if self.path.endswith(("/audio/transcriptions", "/audio/translations")):
            if self.block:
                self.entered.set()
                self.release.wait(timeout=5.0)
            if self.response_mode == "invalid_json":
                raw = b"{not-json"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                self.wfile.flush()
                return
            if self.response_bytes:
                raw = b"x" * int(self.response_bytes)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                self.wfile.flush()
                return
            self._json({"text": "transcribed"})
            return

        try:
            body = json.loads(raw or b"{}")
        except Exception:
            body = {}

        if self.block:
            self.entered.set()
            self.release.wait(timeout=5.0)

        if self.path.endswith("/audio/speech"):
            payload = b"x" * max(1, int(self.response_bytes))
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
            return

        if body.get("stream"):
            content = "x" * max(0, int(self.response_bytes))
            event = json.dumps({"choices": [{"delta": {"content": content}}]}).encode("utf-8")
            payload = (
                b"data: " + event + b"\n\n"
                b"data: [DONE]\n\n"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
            return

        padding = "x" * max(0, int(self.response_bytes))
        self._json(
            {
                "id": "mock",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": padding or "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
                "prompt_tokens_details": {"cached_tokens": 1},
            }
        )


def _app(db_path, port, route_pricing=None, privacy=None, fallback_port=None):
    providers = {
        "mock": {"base_url": f"http://127.0.0.1:{port}/v1", "api_key": "upstream"}
    }
    routes = [
        {
            "provider": "mock",
            "model": "m",
            **({"pricing": route_pricing} if route_pricing else {}),
        }
    ]
    if fallback_port is not None:
        providers["fallback"] = {
            "base_url": f"http://127.0.0.1:{fallback_port}/v1",
            "api_key": "upstream",
        }
        routes.append({"provider": "fallback", "model": "m", "weight": 1e-12})
    audio_routes = [
        {
            "provider": "mock",
            "model": "asr",
            **({"pricing": route_pricing} if route_pricing else {}),
        }
    ]
    if fallback_port is not None:
        audio_routes.append({"provider": "fallback", "model": "asr", "weight": 1e-12})
    return create_app(
        {
            "db_path": str(db_path),
            "health": {"enabled": False},
            "auth": {"api_key": "admin-secret", "admin_key": "admin-secret"},
            "providers": providers,
            "models": [
                {
                    "name": "m",
                    "providers": routes,
                },
                {
                    "name": "tts",
                    "kind": "speech",
                    "providers": [
                        {
                            "provider": "mock",
                            "model": "tts",
                            **({"pricing": route_pricing} if route_pricing else {}),
                        }
                    ],
                },
                {
                    "name": "asr",
                    "kind": "audio",
                    "providers": audio_routes,
                },
            ],
            **({"privacy": privacy} if privacy else {}),
        }
    )


def _create_key(client: TestClient, **policy) -> tuple[str, str]:
    response = client.post(
        "/v1/client-keys",
        headers=ADMIN,
        json={
            "name": f"tenant-{time.time_ns()}",
            "models": ["m", "tts", "asr"],
            **policy,
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    return data["key"], data["client_key"]["id"]


def _start_upstream(reset=True):
    if reset:
        _Upstream.entered.clear()
        _Upstream.release.clear()
        _Upstream.response_bytes = 0
        _Upstream.response_mode = "ok"
        _Upstream.omit_content_length = False
        _Upstream.block = False
        _Upstream.calls = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _chat(secret: str) -> dict:
    return {
        "headers": {"Authorization": f"Bearer {secret}"},
        "json": {
            "model": "m",
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 100,
        },
    }


def test_concurrency_is_held_until_response_completion_and_released(tmp_path):
    server = _start_upstream()
    _Upstream.block = True
    try:
        with TestClient(_app(tmp_path / "concurrency.db", server.server_address[1])) as client:
            secret, key_id = _create_key(client, max_concurrency=1)
            with ThreadPoolExecutor(max_workers=1) as pool:
                first = pool.submit(client.post, "/v1/chat/completions", **_chat(secret))
                assert _Upstream.entered.wait(timeout=5.0)
                blocked = client.post("/v1/chat/completions", **_chat(secret))
                assert blocked.status_code == 429
                assert "concurrency" in blocked.text
                _Upstream.release.set()
                assert first.result(timeout=5.0).status_code == 200

            third = client.post("/v1/chat/completions", **_chat(secret))
            assert third.status_code == 200
            listed = client.get("/v1/client-keys", headers=ADMIN).json()
            record = next(item for item in listed if item["id"] == key_id)
            assert record["max_concurrency"] == 1
    finally:
        _Upstream.release.set()
        server.shutdown()


def test_tpm_rejects_the_request_that_would_exceed_the_minute_budget(tmp_path):
    server = _start_upstream()
    try:
        with TestClient(_app(tmp_path / "tpm.db", server.server_address[1])) as client:
            secret, _ = _create_key(client, tpm=5_000)
            first = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {secret}"},
                json={
                    "model": "m",
                    "messages": [{"role": "user", "content": "hello"}],
                    "max_tokens": 3_000,
                },
            )
            assert first.status_code == 200, first.text
            second = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {secret}"},
                json={
                    "model": "m",
                    "messages": [{"role": "user", "content": "hello"}],
                    "max_tokens": 3_000,
                },
            )
            assert second.status_code == 429
            assert "tpm" in second.text
    finally:
        _Upstream.release.set()
        server.shutdown()


def test_nonstream_and_binary_response_size_limits(tmp_path):
    server = _start_upstream()
    try:
        with TestClient(_app(tmp_path / "response.db", server.server_address[1])) as client:
            secret, _ = _create_key(client, max_response_bytes=256)
            headers = {"Authorization": f"Bearer {secret}"}

            _Upstream.response_bytes = 1_024
            chat = client.post("/v1/chat/completions", headers=headers, json={
                "model": "m",
                "messages": [{"role": "user", "content": "hello"}],
            })
            assert chat.status_code == 502
            assert chat.json()["error"]["code"] == "upstream_response_too_large"

            _Upstream.response_bytes = 1_024
            speech = client.post(
                "/v1/audio/speech",
                headers=headers,
                json={"model": "tts", "input": "hello"},
            )
            assert speech.status_code == 502
            assert speech.json()["error"]["code"] == "upstream_response_too_large"

            _Upstream.response_bytes = 1_024
            with client.stream(
                "POST",
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "m",
                    "messages": [{"role": "user", "content": "hello"}],
                    "stream": True,
                },
            ) as streamed:
                stream_body = "".join(streamed.iter_text())
            assert "upstream_response_too_large" in stream_body
    finally:
        _Upstream.release.set()
        server.shutdown()


def test_cost_uses_selected_route_pricing_cached_tokens_and_units(tmp_path):
    server = _start_upstream()
    db_path = tmp_path / "route-cost.db"
    route_pricing = {
        "input": 1_000_000,
        "cached_input": 100_000,
        "output": 1_000_000,
        "per_request": 0.5,
    }
    try:
        with TestClient(_app(db_path, server.server_address[1], route_pricing)) as client:
            secret, _ = _create_key(client)
            response = client.post("/v1/chat/completions", **_chat(secret))
            assert response.status_code == 200, response.text

        connection = sqlite3.connect(db_path)
        row = connection.execute(
            "SELECT cost,cached_prompt_tokens,billing_units_json,pricing_revision "
            "FROM costs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        connection.close()
        assert abs(float(row[0]) - 4.6) < 1e-9
        assert row[1] == 1
        assert row[2] == '{"requests":1.0}'
        assert row[3]
    finally:
        _Upstream.release.set()
        server.shutdown()


def test_viewer_cannot_read_bodies_until_policy_allows_it(tmp_path):
    server = _start_upstream()
    try:
        with TestClient(_app(tmp_path / "privacy.db", server.server_address[1])) as client:
            chat = client.post(
                "/v1/chat/completions",
                headers=ADMIN,
                json={
                    "model": "m",
                    "messages": [{"role": "user", "content": "private prompt"}],
                },
            )
            assert chat.status_code == 200
            req_id = chat.headers["X-Request-ID"]
            created = client.post(
                "/v1/admin/users",
                headers=ADMIN,
                json={
                    "username": "reader",
                    "password": "reader-password-123",
                    "role": "viewer",
                },
            )
            assert created.status_code == 201, created.text
            login = client.post(
                "/v1/admin/login",
                json={"username": "reader", "password": "reader-password-123"},
            )
            assert login.status_code == 200, login.text

            hidden = client.get(f"/v1/requests/{req_id}")
            assert hidden.status_code == 200
            assert hidden.json()["request"] is None
            assert hidden.json()["response"] is None
            assert hidden.json()["body_redacted"] is True
            group_id = hidden.json()["logical_id"]
            hidden_group = client.get(f"/v1/requests/groups/{group_id}")
            assert hidden_group.status_code == 200
            assert hidden_group.json()["request"] is None
            assert all(item["request"] is None for item in hidden_group.json()["attempts"])

            client.post("/v1/admin/logout", headers={"X-CSRF-Token": client.cookies.get("polygate_csrf")})
            changed = client.put(
                "/v1/config",
                headers=ADMIN,
                json={"privacy": {"body_view_role": "viewer"}},
            )
            assert changed.status_code == 200, changed.text
            login = client.post(
                "/v1/admin/login",
                json={"username": "reader", "password": "reader-password-123"},
            )
            assert login.status_code == 200
            visible = client.get(f"/v1/requests/{req_id}")
            assert visible.status_code == 200
            assert "private prompt" in json.dumps(visible.json()["request"])
            visible_group = client.get(f"/v1/requests/groups/{group_id}")
            assert "private prompt" in json.dumps(visible_group.json()["request"])
    finally:
        _Upstream.release.set()
        server.shutdown()


def test_response_limit_with_unknown_content_length(tmp_path):
    server = _start_upstream()
    try:
        with TestClient(_app(tmp_path / "unknown-length.db", server.server_address[1])) as client:
            secret, _ = _create_key(client, max_response_bytes=256)
            _Upstream.omit_content_length = True
            _Upstream.response_bytes = 1_024
            response = client.post("/v1/chat/completions", **_chat(secret))
            assert response.status_code == 502
            assert response.json()["error"]["code"] == "upstream_response_too_large"
            assert _Upstream.calls == 1
    finally:
        server.shutdown()


def test_transcription_response_limit_is_enforced(tmp_path):
    server = _start_upstream()
    try:
        with TestClient(_app(tmp_path / "transcription-size.db", server.server_address[1])) as client:
            secret, _ = _create_key(client, max_response_bytes=64)
            _Upstream.response_bytes = 1_024
            response = client.post(
                "/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {secret}"},
                data={"model": "asr"},
                files={"file": ("sample.wav", b"RIFF", "audio/wav")},
            )
            assert response.status_code == 502
            assert response.json()["error"]["code"] == "upstream_response_too_large", response.text
            assert _Upstream.calls == 1
    finally:
        server.shutdown()


def test_invalid_transcription_json_is_not_retried(tmp_path):
    primary = _start_upstream()
    fallback = _start_upstream(reset=False)
    _Upstream.response_mode = "invalid_json"
    try:
        app = _app(
            tmp_path / "transcription-outcome.db",
            primary.server_address[1],
            fallback_port=fallback.server_address[1],
        )
        with TestClient(app) as client:
            secret, _ = _create_key(client)
            response = client.post(
                "/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {secret}"},
                data={"model": "asr"},
                files={"file": ("sample.wav", b"RIFF", "audio/wav")},
            )
            assert response.status_code == 502
            assert response.json()["error"]["code"] == "upstream_outcome_unknown"
            assert _Upstream.calls == 1
            entries = client.get("/v1/requests", headers=ADMIN).json()
            assert entries[0]["delivery_state"] == "outcome_unknown"
    finally:
        primary.shutdown()
        fallback.shutdown()


def test_outcome_unknown_settles_reserved_budget(tmp_path):
    server = _start_upstream()
    _Upstream.response_mode = "invalid_json"
    db_path = tmp_path / "outcome-budget.db"
    try:
        app = _app(
            db_path,
            server.server_address[1],
            route_pricing={"per_request": 0.5},
        )
        with TestClient(app) as client:
            secret, _ = _create_key(client, monthly_budget=0.75)
            response = client.post(
                "/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {secret}"},
                data={"model": "asr"},
                files={"file": ("sample.wav", b"RIFF", "audio/wav")},
            )
            assert response.status_code == 502
            assert response.json()["error"]["code"] == "upstream_outcome_unknown"

            blocked = client.post(
                "/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {secret}"},
                data={"model": "asr"},
                files={"file": ("sample.wav", b"RIFF", "audio/wav")},
            )
            assert blocked.status_code == 403
            assert "budget" in blocked.text

        connection = sqlite3.connect(db_path)
        try:
            row = connection.execute(
                "SELECT cost,cost_source,quota_key FROM costs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            lease = connection.execute(
                "SELECT state,actual_cost,settlement_source FROM budget_leases "
                "ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        finally:
            connection.close()
        assert row[0] == 0.5
        assert row[1] == "estimated"
        assert row[2]
        assert lease == ("settled", 0.5, "estimated")
    finally:
        server.shutdown()


def test_owner_only_body_policy_blocks_operator_replay(tmp_path):
    server = _start_upstream()
    try:
        app = _app(
            tmp_path / "replay-privacy.db",
            server.server_address[1],
            privacy={"body_view_role": "owner"},
        )
        with TestClient(app) as client:
            chat = client.post(
                "/v1/chat/completions",
                headers=ADMIN,
                json={
                    "model": "m",
                    "messages": [{"role": "user", "content": "private replay"}],
                },
            )
            assert chat.status_code == 200
            req_id = chat.headers["X-Request-ID"]
            created = client.post(
                "/v1/admin/users",
                headers=ADMIN,
                json={
                    "username": "operator",
                    "password": "operator-password-123",
                    "role": "operator",
                },
            )
            assert created.status_code == 201, created.text
            login = client.post(
                "/v1/admin/login",
                json={"username": "operator", "password": "operator-password-123"},
            )
            assert login.status_code == 200, login.text
            csrf = client.cookies.get("polygate_csrf")

            replay = client.post(
                f"/v1/requests/{req_id}/replay",
                headers={"X-CSRF-Token": csrf},
            )
            assert replay.status_code == 403
            assert "body" in replay.text

            replay_lab = client.post(
                "/v1/replay-lab",
                headers={"X-CSRF-Token": csrf},
                json={"request_id": req_id, "models": ["m"]},
            )
            assert replay_lab.status_code == 403
            assert _Upstream.calls == 1
    finally:
        server.shutdown()


def test_retain_bodies_false_persists_only_metadata(tmp_path):
    server = _start_upstream()
    db_path = tmp_path / "retain-bodies.db"
    try:
        app = _app(
            db_path,
            server.server_address[1],
            privacy={"retain_bodies": False},
        )
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                headers=ADMIN,
                json={
                    "model": "m",
                    "messages": [{"role": "user", "content": "must not be stored"}],
                },
            )
            assert response.status_code == 200

            _Upstream.response_mode = "invalid_json"
            errored = client.post(
                "/v1/audio/transcriptions",
                headers=ADMIN,
                data={"model": "asr"},
                files={"file": ("private.wav", b"RIFF", "audio/wav")},
            )
            assert errored.status_code == 502

        connection = sqlite3.connect(db_path)
        try:
            row = connection.execute(
                "SELECT request_json,response_json,error FROM requests ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            connection.close()
        assert row == (None, None, None)
    finally:
        server.shutdown()


def test_same_display_name_across_workspaces_has_independent_daily_quota(tmp_path):
    server = _start_upstream()
    try:
        with TestClient(_app(tmp_path / "same-name-quota.db", server.server_address[1])) as client:
            keys = []
            for workspace in ("team-a", "team-b"):
                created = client.post(
                    "/v1/client-keys",
                    headers=ADMIN,
                    json={
                        "name": "shared-name",
                        "workspace": workspace,
                        "models": ["m"],
                        "daily_calls": 1,
                    },
                )
                assert created.status_code == 200, created.text
                keys.append(created.json()["key"])

            assert client.post("/v1/chat/completions", **_chat(keys[0])).status_code == 200
            second = client.post("/v1/chat/completions", **_chat(keys[1]))
            assert second.status_code == 200, second.text

            clients = client.get("/v1/status", headers=ADMIN).json()["clients"]
            assert len(clients) == 2
            assert {item["name"] for item in clients.values()} == {"shared-name"}
    finally:
        server.shutdown()


def test_same_display_name_across_workspaces_has_independent_budget(tmp_path):
    server = _start_upstream()
    try:
        app = _app(
            tmp_path / "same-name-budget.db",
            server.server_address[1],
            route_pricing={"per_request": 0.5},
        )
        with TestClient(app) as client:
            keys = []
            for workspace in ("team-a", "team-b"):
                created = client.post(
                    "/v1/client-keys",
                    headers=ADMIN,
                    json={
                        "name": "budget-shared",
                        "workspace": workspace,
                        "models": ["m"],
                        "monthly_budget": 0.75,
                    },
                )
                assert created.status_code == 200, created.text
                keys.append(created.json()["key"])

            assert client.post("/v1/chat/completions", **_chat(keys[0])).status_code == 200
            second = client.post("/v1/chat/completions", **_chat(keys[1]))
            assert second.status_code == 200, second.text
    finally:
        server.shutdown()


def test_same_display_name_across_workspaces_has_independent_concurrency(tmp_path):
    server = _start_upstream()
    _Upstream.block = True
    try:
        with TestClient(_app(tmp_path / "same-name-concurrency.db", server.server_address[1])) as client:
            keys = []
            for workspace in ("team-a", "team-b"):
                created = client.post(
                    "/v1/client-keys",
                    headers=ADMIN,
                    json={
                        "name": "concurrency-shared",
                        "workspace": workspace,
                        "models": ["m"],
                        "max_concurrency": 1,
                    },
                )
                assert created.status_code == 200, created.text
                keys.append(created.json()["key"])

            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(client.post, "/v1/chat/completions", **_chat(keys[0]))
                assert _Upstream.entered.wait(timeout=5.0)
                second = pool.submit(client.post, "/v1/chat/completions", **_chat(keys[1]))
                time.sleep(0.2)
                assert not second.done(), second.result(timeout=0).text
                _Upstream.release.set()
                assert first.result(timeout=5.0).status_code == 200
                assert second.result(timeout=5.0).status_code == 200
    finally:
        _Upstream.release.set()
        server.shutdown()


def test_nested_responses_usage_cache_tokens_are_normalized():
    payload = {
        "response": {
            "usage": {
                "input_tokens": 10,
                "output_tokens": 2,
                "input_tokens_details": {"cached_tokens": 7},
            }
        }
    }
    assert _usage_from_payload(payload) == (10, 2)
    assert _cached_tokens_from_payload(payload) == 7
