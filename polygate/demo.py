"""Self-contained demo environment for a safe first-run experience.

The demo server is deliberately local-only.  It exercises the real gateway
routing, failover, request-log and cost paths while requiring no provider key.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

DEMO_MODEL_INFO = [
    {
        "id": "demo-chat",
        "label": "统一对话",
        "description": "一个 OpenAI 兼容端点调用内置模型，无需外部 Key。",
    },
    {
        "id": "demo-failover",
        "label": "自动故障切换",
        "description": "首选上游返回 5xx 后自动切换备份 Provider，并保留完整尝试链。",
    },
    {
        "id": "demo-tools",
        "label": "能力路由",
        "description": "带 tools 的请求只会进入声明支持工具调用能力的路由。",
    },
    {
        "id": "demo-replay-a",
        "label": "对比模型 A",
        "description": "多模型重放实验室的快速模型。",
    },
    {
        "id": "demo-replay-b",
        "label": "对比模型 B",
        "description": "多模型重放实验室的另一条路由。",
    },
]


class _DemoHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # noqa: ANN002, D401 - stdlib callback
        return

    def _send(self, status: int, body: bytes, media_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", media_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()
        self.close_connection = True

    def _json(self, status: int, payload: object) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json")

    def do_GET(self) -> None:  # noqa: N802 - stdlib callback
        path = urlsplit(self.path).path
        if path.endswith("/models"):
            self._json(
                200,
                {
                    "object": "list",
                    "data": [
                        {"id": item["id"], "object": "model", "owned_by": "polygate-demo"} for item in DEMO_MODEL_INFO
                    ],
                },
            )
            return
        self._json(404, {"error": {"message": "demo endpoint not found"}})

    def do_POST(self) -> None:  # noqa: N802 - stdlib callback
        path = urlsplit(self.path).path
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b""
        if "/broken/" in path:
            message = "demo primary upstream is intentionally unavailable"
            self._json(503, {"error": {"message": message, "type": "demo_upstream_error"}})
            return

        content_type = self.headers.get("Content-Type", "")
        if "application/json" in content_type:
            try:
                payload = json.loads(raw or b"{}")
            except Exception:
                payload = {}
        else:
            payload = {}

        if path.endswith("/chat/completions"):
            self._chat(payload)
        elif path.endswith("/responses"):
            self._responses(payload)
        elif path.endswith("/embeddings"):
            self._embeddings(payload)
        elif path.endswith("/audio/transcriptions"):
            self._json(200, {"text": "polygate 演示语音转写成功", "duration": 1.2})
        elif path.endswith("/audio/translations"):
            self._json(200, {"text": "polygate demo audio translation", "duration": 1.2})
        elif path.endswith("/audio/speech"):
            self._send(200, b"ID3\x04\x00\x00\x00\x00\x00\x00polygate-demo-audio", "audio/mpeg")
        elif path.endswith("/images/generations"):
            self._json(
                200,
                {
                    "created": int(time.time()),
                    "data": [
                        {
                            "url": "data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='64' height='64'><rect width='64' height='64' fill='%231f6b4f'/></svg>"
                        }
                    ],
                },
            )
        elif path.endswith("/rerank"):
            self._json(
                200,
                {
                    "id": "demo-rerank",
                    "results": [
                        {"index": 0, "relevance_score": 0.98},
                        {"index": 1, "relevance_score": 0.41},
                    ],
                    "usage": {"total_tokens": 9},
                },
            )
        else:
            self._json(404, {"error": {"message": "demo endpoint not found"}})

    def _chat(self, payload: dict) -> None:
        model = str(payload.get("model") or "demo-chat")
        prompt = ""
        for message in payload.get("messages") or []:
            if isinstance(message, dict) and message.get("role") == "user":
                content = message.get("content")
                prompt = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        answer = f"polygate 已收到：{prompt[:80]}" if prompt else "polygate 演示请求成功"
        if model.startswith("demo-replay-b"):
            answer += "（模型 B 的对比回答）"
        elif model.startswith("demo-replay-a"):
            answer += "（模型 A 的对比回答）"
        usage = {"prompt_tokens": 18, "completion_tokens": 12, "total_tokens": 30}
        if payload.get("stream"):
            events = [
                {"choices": [{"index": 0, "delta": {"role": "assistant", "content": answer[:12]}}]},
                {"choices": [{"index": 0, "delta": {"content": answer[12:]}}]},
                {"choices": [], "usage": usage},
            ]
            data = (
                b"".join(f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode() for event in events)
                + b"data: [DONE]\n\n"
            )
            self._send(200, data, "text/event-stream")
            return
        self._json(
            200,
            {
                "id": f"chatcmpl-demo-{int(time.time() * 1000)}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}],
                "usage": usage,
            },
        )

    def _responses(self, payload: dict) -> None:
        model = str(payload.get("model") or "demo-chat")
        answer = "polygate Responses API 演示成功"
        if payload.get("stream"):
            events = [
                {"type": "response.created", "response": {"id": "resp_demo", "model": model, "status": "in_progress"}},
                {"type": "response.output_text.delta", "delta": answer},
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_demo",
                        "model": model,
                        "status": "completed",
                        "usage": {"input_tokens": 12, "output_tokens": 7, "total_tokens": 19},
                    },
                },
            ]
            data = (
                b"".join(f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode() for event in events)
                + b"data: [DONE]\n\n"
            )
            self._send(200, data, "text/event-stream")
            return
        self._json(
            200,
            {
                "id": "resp_demo",
                "object": "response",
                "created_at": int(time.time()),
                "status": "completed",
                "model": model,
                "output": [
                    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": answer}]}
                ],
                "usage": {"input_tokens": 12, "output_tokens": 7, "total_tokens": 19},
            },
        )

    def _embeddings(self, payload: dict) -> None:
        self._json(
            200,
            {
                "object": "list",
                "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2, 0.3]}],
                "model": payload.get("model") or "demo-embedding",
                "usage": {"prompt_tokens": 3, "total_tokens": 3},
            },
        )


class DemoUpstream:
    """Local deterministic OpenAI-compatible upstream used only by demo mode."""

    def __init__(self) -> None:
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _DemoHandler)
        self._thread = threading.Thread(target=self._server.serve_forever, name="polygate-demo-upstream", daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


def demo_config(base_url: str, gateway_key: str = "change-me") -> dict:
    """Return a compact configuration that needs no external credentials."""
    base = base_url.rstrip("/")
    return {
        "db_path": "polygate-demo.db",
        "stream_include_usage": True,
        "limits": {"total_timeout": 45, "max_attempts": 6, "retry_backoff": 0.05},
        "budget": {"default_max_output_tokens": 256, "bytes_per_token": 2.0, "reservation_ttl": 300},
        "auth": {"api_key": gateway_key, "admin_key": gateway_key},
        "alerting": {"webhook_url": "", "cooldown": 300, "timeout": 5},
        "health": {"enabled": False, "interval": 60, "failure_threshold": 3, "cooldown": 30},
        "pricing": {
            "demo-chat": {"input": 2, "output": 8},
            "demo-failover": {"input": 2, "output": 8},
            "demo-tools": {"input": 2, "output": 8},
            "demo-replay-a": {"input": 1, "output": 4},
            "demo-replay-b": {"input": 3, "output": 12},
            "*": {"input": 0, "output": 0},
        },
        "providers": {
            "demo-primary": {"base_url": f"{base}/broken/v1", "api_key": "demo-primary", "timeout": 20},
            "demo-backup": {"base_url": f"{base}/v1", "api_key": "demo-backup", "timeout": 20},
            "demo-tools": {"base_url": f"{base}/v1", "api_key": "demo-tools", "timeout": 20},
        },
        "models": [
            {"name": "demo-chat", "providers": [{"provider": "demo-backup", "model": "demo-chat"}]},
            {
                "name": "demo-failover",
                "providers": [
                    {
                        "provider": "demo-primary",
                        "model": "demo-failover",
                        "weight": 1,
                        "capabilities": ["stream", "tools", "json"],
                    },
                    {
                        "provider": "demo-backup",
                        "model": "demo-failover",
                        "weight": 0,
                        "capabilities": ["stream", "tools", "json"],
                    },
                ],
            },
            {
                "name": "demo-tools",
                "providers": [
                    {"provider": "demo-primary", "model": "demo-tools", "weight": 1, "capabilities": ["stream"]},
                    {
                        "provider": "demo-tools",
                        "model": "demo-tools",
                        "weight": 0,
                        "capabilities": ["stream", "tools", "json", "vision"],
                    },
                ],
            },
            {"name": "demo-replay-a", "providers": [{"provider": "demo-backup", "model": "demo-replay-a"}]},
            {"name": "demo-replay-b", "providers": [{"provider": "demo-tools", "model": "demo-replay-b"}]},
            {
                "name": "demo-embedding",
                "kind": "embeddings",
                "providers": [{"provider": "demo-backup", "model": "demo-embedding"}],
            },
            {"name": "demo-audio", "kind": "audio", "providers": [{"provider": "demo-backup", "model": "demo-audio"}]},
            {
                "name": "demo-responses",
                "kind": "responses",
                "providers": [{"provider": "demo-backup", "model": "demo-responses"}],
            },
            {"name": "demo-image", "kind": "images", "providers": [{"provider": "demo-backup", "model": "demo-image"}]},
            {
                "name": "demo-speech",
                "kind": "speech",
                "providers": [{"provider": "demo-backup", "model": "demo-speech"}],
            },
            {
                "name": "demo-translation",
                "kind": "translation",
                "providers": [{"provider": "demo-backup", "model": "demo-translation"}],
            },
            {
                "name": "demo-rerank",
                "kind": "rerank",
                "providers": [{"provider": "demo-backup", "model": "demo-rerank"}],
            },
        ],
    }


def demo_status() -> dict:
    return {
        "enabled": True,
        "title": "十分钟看懂 polygate",
        "subtitle": "所有场景均在本地隔离运行，不发送数据到外部 Provider。",
        "models": DEMO_MODEL_INFO,
        "steps": [
            {"id": "chat", "label": "发出第一个统一请求", "detail": "同一个 OpenAI 兼容端点调用内置模型"},
            {"id": "failover", "label": "制造一次上游故障", "detail": "首选 Provider 返回 503，网关自动切换"},
            {"id": "tools", "label": "验证能力路由", "detail": "工具请求只会命中兼容路由"},
            {"id": "replay", "label": "并排比较两个模型", "detail": "复用同一请求，比较状态、延迟和成本"},
            {"id": "budget", "label": "触发客户端预算保护", "detail": "虚拟 Key 预算耗尽后返回明确错误"},
        ],
    }


def seed_demo_history(store, reqlog, cost, *, now: float | None = None) -> int:
    """Seed a small, explicitly synthetic history for the demo charts."""
    if store is None or reqlog is None or cost is None or store.total_calls() > 0:
        return 0
    end = float(now or time.time())
    rows = 0
    models = ("demo-chat", "demo-failover", "demo-tools", "demo-replay-a", "demo-replay-b")
    for day_offset in range(6, -1, -1):
        count = 4 + (6 - day_offset)
        for index in range(count):
            ts = end - day_offset * 86400 - index * 700
            model = models[(day_offset + index) % len(models)]
            status = "error" if index == 0 and day_offset in (2, 5) else "ok"
            prompt = 24 + index * 3
            completion = 8 + index
            latency = 180.0 + day_offset * 21 + index * 9
            store.record(model, "demo-backup", status, prompt, completion, latency, ts=ts)
            if day_offset == 0:
                reqlog.log(
                    req_id=f"demo-seed-{index}",
                    logical_id=f"demo-seed-{index}",
                    endpoint="/v1/chat/completions",
                    model=model,
                    provider="demo-backup",
                    key_label="demo-backup",
                    status=status,
                    status_code=200 if status == "ok" else 503,
                    latency_ms=latency,
                    request={"model": model, "messages": [{"role": "user", "content": "演示历史请求"}]},
                    response={"choices": [{"message": {"role": "assistant", "content": "演示历史响应"}}]}
                    if status == "ok"
                    else None,
                    error=None if status == "ok" else "演示故障",
                    client="演示工作区",
                    upstream_model=model,
                    ts=ts,
                )
            if status == "ok":
                amount = round((prompt * 2 + completion * 8) / 1_000_000, 8)
                cost.add("demo-backup", model, prompt, completion, amount, client="演示工作区", ts=ts)
            rows += 1
    return rows
