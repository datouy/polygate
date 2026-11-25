"""Failure-injection coverage for retries, outcomes and stream deadlines."""

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import uvicorn
from fastapi.testclient import TestClient

from polygate.server import create_app


class StatusUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    status = 200
    retry_after = None
    calls = 0

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        type(self).calls += 1
        payload = json.dumps(
            {
                "id": "status-test",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
        ).encode()
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        if type(self).retry_after is not None:
            self.send_header("Retry-After", str(type(self).retry_after))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)
        self.wfile.flush()
        self.close_connection = True


class DisconnectUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    calls = 0

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        type(self).calls += 1
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        finally:
            self.connection.close()


class SlowStreamUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n')
        self.wfile.flush()
        time.sleep(0.6)
        try:
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except OSError:
            pass
        self.close_connection = True


class TruncatedStreamUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", "1000")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n')
        self.wfile.flush()
        self.close_connection = True


def _start(handler):
    handler.calls = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _routes(first_port: int, second_port: int | None = None, *, total_timeout: float = 2.0):
    providers = {
        "first": {
            "base_url": f"http://127.0.0.1:{first_port}/v1",
            "api_keys": ["key-1", "key-2"],
        }
    }
    routes = [{"provider": "first", "model": "m", "weight": 1.0}]
    if second_port is not None:
        providers["second"] = {
            "base_url": f"http://127.0.0.1:{second_port}/v1",
            "api_key": "backup-key",
        }
        routes.append({"provider": "second", "model": "m", "weight": 0.0})
    return providers, routes, {"total_timeout": total_timeout, "max_attempts": 8}


def _body():
    return {"model": "m", "messages": [{"role": "user", "content": "hi"}]}


def test_429_tries_another_provider_without_waiting_for_retry_after(tmp_path):
    class LimitedUpstream(StatusUpstream):
        status = 429
        retry_after = 4

    first = _start(LimitedUpstream)
    second = _start(StatusUpstream)
    providers, routes, limits = _routes(
        first.server_address[1],
        second.server_address[1],
        total_timeout=1.5,
    )
    app = create_app(
        {
            "db_path": str(tmp_path / "retry-after.db"),
            "health": {"enabled": False},
            "providers": providers,
            "models": [{"name": "m", "providers": routes}],
            "limits": limits,
        }
    )
    try:
        started = time.monotonic()
        with TestClient(app) as client:
            response = client.post("/v1/chat/completions", json=_body())
            assert response.status_code == 200, response.text
        assert time.monotonic() - started < 1.5
        assert LimitedUpstream.calls == 2
        assert StatusUpstream.calls == 1
    finally:
        first.shutdown()
        second.shutdown()


def test_all_429_preserves_largest_retry_after(tmp_path):
    class ShortRetry(StatusUpstream):
        status = 429
        retry_after = 2

    class LongRetry(StatusUpstream):
        status = 429
        retry_after = 4

    first = _start(ShortRetry)
    second = _start(LongRetry)
    providers, routes, limits = _routes(first.server_address[1], second.server_address[1])
    app = create_app(
        {
            "db_path": str(tmp_path / "all-429.db"),
            "health": {"enabled": False},
            "providers": providers,
            "models": [{"name": "m", "providers": routes}],
            "limits": limits,
        }
    )
    try:
        with TestClient(app) as client:
            response = client.post("/v1/chat/completions", json=_body())
            assert response.status_code == 429
            assert response.headers["retry-after"] == "4"
    finally:
        first.shutdown()
        second.shutdown()


def test_all_keys_401_keeps_authentication_status(tmp_path):
    class UnauthorizedUpstream(StatusUpstream):
        status = 401

    upstream = _start(UnauthorizedUpstream)
    providers = {
        "first": {
            "base_url": f"http://127.0.0.1:{upstream.server_address[1]}/v1",
            "api_keys": ["key-1", "key-2"],
        }
    }
    app = create_app(
        {
            "db_path": str(tmp_path / "all-401.db"),
            "health": {"enabled": False},
            "providers": providers,
            "models": [{"name": "m", "providers": [{"provider": "first", "model": "m"}]}],
            "limits": {"total_timeout": 2, "max_attempts": 8, "retry_backoff": 0},
        }
    )
    try:
        with TestClient(app) as client:
            response = client.post("/v1/chat/completions", json=_body())
            assert response.status_code == 401
            assert response.json()["error"]["type"] == "authentication_error"
        assert UnauthorizedUpstream.calls == 2
    finally:
        upstream.shutdown()


def test_5xx_skips_remaining_keys_for_same_provider(tmp_path):
    class FailingUpstream(StatusUpstream):
        status = 503

    first = _start(FailingUpstream)
    second = _start(StatusUpstream)
    providers, routes, limits = _routes(first.server_address[1], second.server_address[1])
    app = create_app(
        {
            "db_path": str(tmp_path / "fivexx.db"),
            "health": {"enabled": False},
            "providers": providers,
            "models": [{"name": "m", "providers": routes}],
            "limits": limits,
        }
    )
    try:
        with TestClient(app) as client:
            response = client.post("/v1/chat/completions", json=_body())
            assert response.status_code == 200, response.text
        assert FailingUpstream.calls == 1
        assert StatusUpstream.calls == 1
    finally:
        first.shutdown()
        second.shutdown()


def test_outcome_unknown_is_not_retried(tmp_path):
    first = _start(DisconnectUpstream)
    second = _start(StatusUpstream)
    providers, routes, limits = _routes(first.server_address[1], second.server_address[1])
    app = create_app(
        {
            "db_path": str(tmp_path / "unknown.db"),
            "health": {"enabled": False},
            "providers": providers,
            "models": [{"name": "m", "providers": routes}],
            "limits": limits,
        }
    )
    try:
        with TestClient(app) as client:
            response = client.post("/v1/chat/completions", json=_body())
            assert response.status_code == 502
            assert response.json()["error"]["code"] == "upstream_outcome_unknown"
            entries = client.get("/v1/requests").json()
            assert entries[0]["delivery_state"] == "outcome_unknown"
        assert DisconnectUpstream.calls == 1
        assert StatusUpstream.calls == 0
    finally:
        first.shutdown()
        second.shutdown()


def test_total_timeout_closes_started_sse(tmp_path):
    upstream = _start(SlowStreamUpstream)
    providers, routes, limits = _routes(
        upstream.server_address[1], total_timeout=0.2
    )
    app = create_app(
        {
            "db_path": str(tmp_path / "slow-stream.db"),
            "health": {"enabled": False},
            "providers": providers,
            "models": [{"name": "m", "providers": routes}],
            "limits": limits,
        }
    )
    try:
        with TestClient(app) as client:
            with client.stream(
                "POST",
                "/v1/chat/completions",
                json={**_body(), "stream": True},
            ) as response:
                body = "".join(response.iter_text())
            assert response.status_code == 200
            assert '"code": "request_timeout"' in body
            assert "data: [DONE]" not in body

            entries = client.get("/v1/requests").json()
            assert entries[0]["status"] == "error"
            assert entries[0]["status_code"] == 200
            assert entries[0]["delivery_state"] == "response_started"
            detail = client.get(f"/v1/requests/{entries[0]['req_id']}").json()
            assert "deadline exceeded" in detail["error"]
            assert detail["response"]["terminal_state"] == "timeout"
            costs = client.get("/v1/costs").json()
            assert costs["by_source"][0]["source"] == "unreported_usage"
    finally:
        upstream.shutdown()


def test_client_disconnect_has_explicit_stream_terminal_state(tmp_path):
    upstream = _start(SlowStreamUpstream)
    providers, routes, limits = _routes(
        upstream.server_address[1], total_timeout=5.0
    )
    app = create_app(
        {
            "db_path": str(tmp_path / "disconnect.db"),
            "health": {"enabled": False},
            "providers": providers,
            "models": [{"name": "m", "providers": routes}],
            "limits": limits,
        }
    )

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=0,
        log_level="critical",
        lifespan="on",
        access_log=False,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="polygate-disconnect-test", daemon=True)
    try:
        thread.start()
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        port = server.servers[0].sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"
        with httpx.Client(base_url=base_url, timeout=5.0) as client:
            with client.stream(
                "POST",
                "/v1/chat/completions",
                json={**_body(), "stream": True},
            ) as response:
                iterator = response.iter_text()
                assert "first" in next(iterator)

            entries = []
            for _ in range(20):
                entries = client.get("/v1/requests").json()
                if entries:
                    break
                time.sleep(0.05)
            assert entries
            detail = client.get(f"/v1/requests/{entries[0]['req_id']}").json()
            assert detail["status"] == "error"
            assert detail["response"]["terminal_state"] == "client_disconnected"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        upstream.shutdown()


def test_truncated_upstream_stream_emits_one_error_terminal(tmp_path):
    upstream = _start(TruncatedStreamUpstream)
    providers, routes, limits = _routes(upstream.server_address[1])
    app = create_app(
        {
            "db_path": str(tmp_path / "truncated.db"),
            "health": {"enabled": False},
            "providers": providers,
            "models": [{"name": "m", "providers": routes}],
            "limits": limits,
        }
    )
    try:
        with TestClient(app) as client:
            with client.stream(
                "POST",
                "/v1/chat/completions",
                json={**_body(), "stream": True},
            ) as response:
                body = "".join(response.iter_text())
            assert response.status_code == 200
            assert body.count('"type": "upstream_stream_error"') == 1
            assert "data: [DONE]" not in body

            entries = client.get("/v1/requests").json()
            assert entries[0]["status"] == "error"
            detail = client.get(f"/v1/requests/{entries[0]['req_id']}").json()
            assert detail["response"]["terminal_state"] == "upstream_error"
    finally:
        upstream.shutdown()
